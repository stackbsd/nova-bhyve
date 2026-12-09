"""Tests for rebuilding an instance's root disk from a new image."""

import os
import unittest
from unittest import mock

from oslo_utils import units

from nova import exception as nova_exception
from nova import objects
from nova_bhyve import driver as driver_mod
from nova_bhyve import images, machine
from nova_bhyve.storage import zfs
from tests.test_boot_from_volume import make_volume_bdi
from tests.test_local_disks import (
    EPH0,
    ROOT,
    SWAP,
    UUID,
    LocalDiskTestCase,
    make_bdi,
    make_instance,
)
from tests.test_volumes import make_bdm

objects.register_all()

BASE = "tank/nova/images/%s@base" % "22222222-3333-4444-5555-666666666666"


def make_image_meta(disk_format="raw"):
    """Return image metadata for a rebuild target."""
    return objects.ImageMeta.from_dict(
        {
            "id": "22222222-3333-4444-5555-666666666666",
            "disk_format": disk_format,
            "properties": {},
        }
    )


def detach_block_devices(context, bdms, detach_root_bdm=True):
    """Stand in for the detach callback of the compute manager."""


def prep_block_device(context, instance, bdms):
    """Stand in for the attach callback of the compute manager."""


class RebuildTestCase(LocalDiskTestCase):
    """Base with a patched image cache and config drive."""

    def setUp(self):
        """Patch the image cache and the config drive out of the rebuild."""
        super().setUp()
        self.ensure_cached = mock.patch.object(images, "ensure_cached").start()
        self.ensure_cached.return_value = (BASE, 10 * units.Gi)
        self.clone = mock.patch.object(zfs, "clone").start()
        self.destroy = mock.patch.object(zfs, "destroy_volume_and_snapshots").start()
        self.required_by = mock.patch.object(
            driver_mod.configdrive, "required_by", return_value=False
        ).start()
        self.driver._make_config_drive = mock.Mock()

        # a clone takes the size of the image's base snapshot
        self.clone.side_effect = lambda snapshot, dataset: self.zfs.volumes.__setitem__(
            dataset, self.ensure_cached.return_value[1]
        )

        # a real destroy drops the zvol along with its snapshots
        self.destroy.side_effect = self.destroy_zvol

        self.zfs.volumes.update(
            {ROOT: 10 * units.Gi, EPH0: units.Gi, SWAP: 512 * units.Mi}
        )

    def destroy_zvol(self, dataset):
        """Remove a zvol and its snapshots from the fake."""
        self.zfs.snapshots = {
            name: size
            for name, size in self.zfs.snapshots.items()
            if name.split("@")[0] != dataset
        }
        self.zfs.volumes.pop(dataset, None)

    def rebuild(self, **kwargs):
        """Run a rebuild against the test instance and the fake zfs."""
        block_device_info = kwargs.pop(
            "block_device_info", make_bdi([("/dev/vdb", 1)], swap_mb=512)
        )
        attached = kwargs.pop("attached", block_device_info)
        image_meta = kwargs.pop("image_meta", make_image_meta())
        detach = mock.create_autospec(detach_block_devices)
        attach = mock.create_autospec(prep_block_device, return_value=attached)
        self.instance = make_instance()
        self.driver.rebuild(
            None,
            self.instance,
            image_meta,
            [],
            "admin-pass",
            None,
            [],
            detach,
            attach,
            block_device_info=block_device_info,
            **kwargs,
        )
        return detach, attach


class RootRebuildTestCase(RebuildTestCase):
    """Replacement of the root zvol with a clone of the new image."""

    def test_clones_the_new_root(self):
        """Clone the new root at the flavor size."""
        self.rebuild()
        self.clone.assert_called_once_with(BASE, ROOT)
        self.assertEqual(10 * units.Gi, self.zfs.volumes[ROOT])

    def test_destroys_the_old_root_before_cloning(self):
        """Destroy the old root zvol before cloning the new one."""
        calls = []
        self.destroy.side_effect = lambda dataset: (
            calls.append(("destroy", dataset)),
            self.destroy_zvol(dataset),
        )
        self.clone.side_effect = lambda snapshot, dataset: (
            calls.append(("clone", dataset)),
            self.zfs.volumes.__setitem__(dataset, 10 * units.Gi),
        )
        self.rebuild(preserve_ephemeral=True)
        self.assertEqual([("destroy", ROOT), ("clone", ROOT)], calls)

    def test_grows_the_root_to_the_flavor(self):
        """Grow a smaller image up to the flavor root size."""
        self.ensure_cached.return_value = (BASE, 5 * units.Gi)
        self.rebuild()
        self.assertEqual(10 * units.Gi, self.zfs.volumes[ROOT])

    def test_redefines_and_starts_the_guest(self):
        """Redefine the domain and power on the guest."""
        self.rebuild()
        spec = self.driver._machine.define.call_args.args[0]
        self.assertEqual(zfs.device_path(ROOT), spec.root_dev)
        self.driver._machine.start.assert_called_once_with(UUID)


class VolumeRebuildTestCase(RebuildTestCase):
    """Handling of data volumes across a rebuild."""

    def test_detaches_after_shutdown_and_before_undefine(self):
        """Detach the volumes from a stopped and still defined guest."""
        calls = mock.Mock()
        calls.attach_mock(self.driver._machine.shutdown, "shutdown")
        calls.attach_mock(self.driver._machine.undefine, "undefine")
        detach = mock.create_autospec(detach_block_devices)
        calls.attach_mock(detach, "detach")
        self.driver.rebuild(
            None,
            make_instance(),
            make_image_meta(),
            [],
            None,
            None,
            [],
            detach,
            mock.create_autospec(prep_block_device, return_value=make_bdi()),
            block_device_info=make_bdi(),
        )
        self.assertEqual(
            ["shutdown", "detach", "undefine"], [call[0] for call in calls.mock_calls]
        )

    def test_reattaches_with_the_instance(self):
        """Call the attach callback with the context, instance and mappings."""
        _detach, attach = self.rebuild()
        attach.assert_called_once_with(None, self.instance, [])

    def test_defines_the_reattached_volumes(self):
        """Define the domain from the mappings the attach callback returns."""
        attached = make_bdi([("/dev/vdb", 1)], swap_mb=512)
        attached["block_device_mapping"] = [make_bdm("/dev/vdc")]
        self.rebuild(attached=attached)
        spec = self.driver._machine.define.call_args.args[0]
        self.assertEqual(("vdc",), tuple(v.target_dev for v in spec.volumes))


class LocalDiskRebuildTestCase(RebuildTestCase):
    """Ephemeral and swap zvols under preserve_ephemeral."""

    def test_recreates_the_local_disks(self):
        """Remake the local disks when preserve_ephemeral is false."""
        self.zfs.snapshots[EPH0 + "@old"] = units.Gi
        self.rebuild()
        self.assertEqual(
            {EPH0: units.Gi, SWAP: 512 * units.Mi},
            {name: size for name, size in self.zfs.volumes.items() if name != ROOT},
        )
        self.assertEqual({}, self.zfs.snapshots)

    def test_preserves_the_local_disks(self):
        """Leave the local disks in place when preserve_ephemeral is true."""
        self.zfs.snapshots[EPH0 + "@old"] = units.Gi
        self.rebuild(preserve_ephemeral=True)
        local = {name: size for name, size in self.zfs.volumes.items() if name != ROOT}
        self.assertEqual({EPH0: units.Gi, SWAP: 512 * units.Mi}, local)
        self.assertIn(EPH0 + "@old", self.zfs.snapshots)


class ConfigDriveRebuildTestCase(RebuildTestCase):
    """Config drive of a rebuilt instance."""

    def iso_path(self):
        """Create the instance directory and return its config drive path."""
        directory = os.path.join(self.tmp.name, UUID)
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, machine.CONFIG_DRIVE_NAME)

    def test_builds_a_required_config_drive(self):
        """Build the config drive with the new password when one is required."""
        self.required_by.return_value = True
        self.rebuild()
        self.driver._make_config_drive.assert_called_once_with(
            self.instance, [], "admin-pass", None
        )

    def test_builds_no_config_drive_unless_required(self):
        """Skip the config drive for an instance that does not use one."""
        self.rebuild()
        self.driver._make_config_drive.assert_not_called()
        spec = self.driver._machine.define.call_args.args[0]
        self.assertIsNone(spec.iso_path)

    def test_removes_a_stale_config_drive(self):
        """Remove the previous iso so that it is not attached again."""
        path = self.iso_path()
        with open(path, "w") as handle:
            handle.write("old")
        self.rebuild()
        self.assertFalse(os.path.exists(path))
        spec = self.driver._machine.define.call_args.args[0]
        self.assertIsNone(spec.iso_path)


class RefusalTestCase(RebuildTestCase):
    """Rebuilds turned away before the guest is touched."""

    def assert_untouched(self):
        """Assert the guest is still defined with its original disks."""
        self.driver._machine.shutdown.assert_not_called()
        self.driver._machine.undefine.assert_not_called()
        self.clone.assert_not_called()
        self.assertEqual(
            {ROOT: 10 * units.Gi, EPH0: units.Gi, SWAP: 512 * units.Mi},
            self.zfs.volumes,
        )

    def test_leaves_a_reimage_to_nova(self):
        """Hand the reimage of a root volume to nova's default rebuild."""
        with self.assertRaises(NotImplementedError):
            self.rebuild(reimage_boot_volume=True)
        self.ensure_cached.assert_not_called()
        self.assert_untouched()

    def test_leaves_a_volume_backed_instance_to_nova(self):
        """Hand a volume-backed instance to nova's default rebuild."""
        with self.assertRaises(NotImplementedError):
            self.rebuild(block_device_info=make_volume_bdi())
        self.ensure_cached.assert_not_called()
        self.assert_untouched()

    def test_refuses_an_unsupported_image_format(self):
        """Refuse an image in a format the driver cannot boot."""
        with self.assertRaises(nova_exception.ImageUnacceptable):
            self.rebuild(image_meta=make_image_meta(disk_format="vmdk"))
        self.ensure_cached.assert_not_called()
        self.assert_untouched()

    def test_a_failed_image_fetch_leaves_the_guest_alone(self):
        """Keep the guest and its disks when the image cannot be cached."""
        self.ensure_cached.side_effect = RuntimeError("download failed")
        with self.assertRaises(RuntimeError):
            self.rebuild()
        self.assert_untouched()


class FailureTestCase(RebuildTestCase):
    """Rebuilds that fail after the root is replaced."""

    def setUp(self):
        """Fail the start of the rebuilt guest."""
        super().setUp()
        self.driver._machine.start.side_effect = RuntimeError("start failed")
        self.driver._disconnect_volume = mock.Mock()

    def test_a_failed_start_keeps_the_disks(self):
        """Keep the new root and the local disks when the start fails."""
        with self.assertRaises(RuntimeError):
            self.rebuild(preserve_ephemeral=True)
        self.assertEqual(
            {ROOT: 10 * units.Gi, EPH0: units.Gi, SWAP: 512 * units.Mi},
            self.zfs.volumes,
        )

    def test_a_failed_start_disconnects_the_volumes(self):
        """Log out of the reattached volumes when the start fails."""
        attached = make_bdi()
        attached["block_device_mapping"] = [make_bdm("/dev/vdb")]
        with self.assertRaises(RuntimeError):
            self.rebuild(attached=attached)
        self.driver._disconnect_volume.assert_called_once_with(
            attached["block_device_mapping"][0]["connection_info"]
        )


class CallLoggingTestCase(RebuildTestCase):
    """Secrets in the logged driver calls."""

    def test_rebuild_does_not_log_the_password(self):
        """Redact the admin password passed by position."""
        with self.assertLogs(driver_mod.LOG.logger, "INFO") as logs:
            self.rebuild()
        self.assertNotIn("admin-pass", "\n".join(logs.output))
        self.assertIn(driver_mod.REDACTED, "\n".join(logs.output))

    def test_redacts_secret_keyword_arguments(self):
        """Redact the password and injected files passed by keyword."""
        described = driver_mod.describe_call(
            driver_mod.BhyveDriver.rebuild,
            (),
            {"admin_password": "s3cret", "injected_files": [("/a", "b")], "bdms": []},
        )
        self.assertEqual(
            "admin_password=<redacted>, injected_files=<redacted>, bdms=[]", described
        )

    def test_set_admin_password_does_not_log_the_password(self):
        """Redact the password in the refusal of a password change."""
        with self.assertLogs(driver_mod.LOG.logger, "INFO") as logs:
            with self.assertRaises(NotImplementedError):
                self.driver.set_admin_password(make_instance(), "s3cret")
        self.assertNotIn("s3cret", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
