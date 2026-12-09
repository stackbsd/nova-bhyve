"""Tests for rebuilding an instance's root disk from a new image."""

import unittest
from unittest import mock

from oslo_utils import units

from nova import objects
from nova_bhyve import driver as driver_mod
from nova_bhyve import exception, images
from nova_bhyve.storage import zfs
from tests.test_local_disks import (
    EPH0,
    ROOT,
    SWAP,
    UUID,
    LocalDiskTestCase,
    make_bdi,
    make_instance,
)

objects.register_all()

BASE = "tank/nova/images/%s@base" % "22222222-3333-4444-5555-666666666666"


def make_image_meta():
    """Return image metadata for a rebuild target."""
    return objects.ImageMeta.from_dict(
        {"id": "22222222-3333-4444-5555-666666666666", "properties": {}}
    )


class RebuildTestCase(LocalDiskTestCase):
    """A rebuild swaps the root zvol for a clone of the new image."""

    def setUp(self):
        """Patch the image cache and the config drive out of the rebuild."""
        super().setUp()
        self.ensure_cached = mock.patch.object(images, "ensure_cached").start()
        self.ensure_cached.return_value = (BASE, 10 * units.Gi)
        self.clone = mock.patch.object(zfs, "clone").start()
        self.destroy = mock.patch.object(zfs, "destroy_volume_and_snapshots").start()
        mock.patch.object(
            driver_mod.configdrive, "required_by", return_value=False
        ).start()
        self.driver._make_config_drive = mock.Mock()

        # a clone takes the size of the image's base snapshot
        self.clone.side_effect = lambda snapshot, dataset: self.zfs.volumes.__setitem__(
            dataset, self.ensure_cached.return_value[1]
        )

        # destroying a zvol drops it and its snapshots, as a real one would
        self.destroy.side_effect = self._destroy

    def _destroy(self, dataset):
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
        detach = kwargs.pop("detach_block_devices", mock.Mock())
        attach = kwargs.pop("attach_block_devices", mock.Mock())
        self.driver.rebuild(
            None,
            make_instance(),
            make_image_meta(),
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
    """The root zvol is replaced with a clone of the new image."""

    def setUp(self):
        """Give the instance a root, an ephemeral and a swap."""
        super().setUp()
        self.zfs.volumes.update(
            {ROOT: 10 * units.Gi, EPH0: units.Gi, SWAP: 512 * units.Mi}
        )

    def test_clones_the_new_root(self):
        """The old root is gone and the new root is a clone at the flavor size."""
        self.rebuild()
        self.clone.assert_called_once_with(BASE, ROOT)
        self.assertEqual(10 * units.Gi, self.zfs.volumes[ROOT])

    def test_destroys_the_old_root_before_cloning(self):
        """The old root zvol is destroyed before the new one is cloned."""
        calls = []
        self.destroy.side_effect = lambda dataset: (
            calls.append(("destroy", dataset)),
            self._destroy(dataset),
        )
        self.clone.side_effect = lambda snapshot, dataset: (
            calls.append(("clone", dataset)),
            self.zfs.volumes.__setitem__(dataset, 10 * units.Gi),
        )
        self.rebuild(preserve_ephemeral=True)
        self.assertEqual([("destroy", ROOT), ("clone", ROOT)], calls)

    def test_grows_the_root_to_the_flavor(self):
        """A smaller image is grown up to the flavor root size."""
        self.ensure_cached.return_value = (BASE, 5 * units.Gi)
        self.rebuild()
        self.assertEqual(10 * units.Gi, self.zfs.volumes[ROOT])

    def test_redefines_and_starts_the_guest(self):
        """The domain is redefined and the guest is powered on."""
        self.rebuild()
        spec = self.driver._machine.define.call_args.args[0]
        self.assertEqual(zfs.device_path(ROOT), spec.root_dev)
        self.driver._machine.start.assert_called_once_with(UUID)

    def test_detaches_and_reattaches_the_volumes(self):
        """Block devices are detached before and reattached after the rebuild."""
        detach, attach = self.rebuild()
        detach.assert_called_once()
        attach.assert_called_once()


class LocalDiskRebuildTestCase(RebuildTestCase):
    """The ephemeral and swap zvols follow preserve_ephemeral."""

    def setUp(self):
        """Give the instance an ephemeral and a swap zvol."""
        super().setUp()
        self.zfs.volumes.update(
            {ROOT: 10 * units.Gi, EPH0: units.Gi, SWAP: 512 * units.Mi}
        )

    def test_recreates_the_local_disks(self):
        """With preserve_ephemeral false the local disks are remade."""
        self.rebuild()
        self.assertEqual(
            {EPH0: units.Gi, SWAP: 512 * units.Mi},
            {name: size for name, size in self.zfs.volumes.items() if name != ROOT},
        )
        self.assertIn(EPH0, self.zfs.volumes)

    def test_preserves_the_local_disks(self):
        """With preserve_ephemeral true the local disks are left in place."""
        self.rebuild(preserve_ephemeral=True)
        local = {name: size for name, size in self.zfs.volumes.items() if name != ROOT}
        self.assertEqual({EPH0: units.Gi, SWAP: 512 * units.Mi}, local)


class ReimageVolumeTestCase(RebuildTestCase):
    """Reimaging a volume-backed root is refused."""

    def setUp(self):
        """Give the instance a root zvol."""
        super().setUp()
        self.zfs.volumes[ROOT] = 10 * units.Gi

    def test_refuses_reimage_boot_volume(self):
        """A reimage of a volume-backed root raises before touching zfs."""
        with self.assertRaises(exception.BhyveDriverError):
            self.rebuild(reimage_boot_volume=True)
        self.ensure_cached.assert_not_called()
        self.clone.assert_not_called()
        self.assertEqual({ROOT: 10 * units.Gi}, self.zfs.volumes)


class RollbackTestCase(RebuildTestCase):
    """A failed rebuild leaves no new root or local disks behind."""

    def test_a_failed_start_leaves_no_root(self):
        """A start that fails removes the cloned root and the local disks."""
        self.zfs.volumes.update({ROOT: 10 * units.Gi, EPH0: units.Gi})
        self.driver._machine.start.side_effect = RuntimeError("start failed")
        with self.assertRaises(RuntimeError):
            self.rebuild()
        self.assertNotIn(ROOT, self.zfs.volumes)
        self.assertNotIn(EPH0, self.zfs.volumes)


if __name__ == "__main__":
    unittest.main()
