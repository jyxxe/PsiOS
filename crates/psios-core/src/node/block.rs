//! Observe Linux block devices and seal their kernel identity for later comparison.
mod attachment;

pub(super) use super::sysfs::valid_digest;
use super::sysfs::{BELOW, DIRECTORY, attribute, inventory_page};
use crate::{Result, err, host::Work, now, require};
use psios_api::{BlockInventoryQuery, canonical, sha256};
use rustix::{
    fd::OwnedFd,
    fs::{Dir, FileType, Mode, OFlags, fstat, open, openat, openat2, readlinkat},
    io::Errno,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    ffi::{CStr, OsStr},
    fs, io,
    os::unix::{ffi::OsStrExt, fs::MetadataExt},
    path::{Component, Path, PathBuf},
};

pub const TOOL: &str = "node.block_layout";
pub(crate) const PAGED_INVENTORY_FORMAT: u32 = crate::local_read_tools::NODE_INVENTORY_FORMAT + 1;
const SYSFS: &str = "/sys";
const LAYOUT_ROWS: usize = 512;
const INVENTORY_ROWS: usize = 1024;

fn decimal<T: std::str::FromStr + ToString>(value: &str) -> Option<T> {
    let number = value.parse::<T>().ok()?;
    (number.to_string() == value).then_some(number)
}

pub(super) fn device_number(value: &str) -> Option<(u32, u32)> {
    let (major, minor) = value.split_once(':')?;
    let (major, minor) = (decimal(major)?, decimal(minor)?);
    (major <= 4095 && minor <= 1048575).then_some((major, minor))
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Fence {
    pub(super) boot_id: String,
    pub(super) disk_sequence: String,
    pub(super) layout_digest: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) attachment_digest: Option<String>,
}

impl Fence {
    pub(super) fn valid(&self) -> bool {
        valid_boot(&self.boot_id)
            && valid_sequence(&self.disk_sequence)
            && valid_digest(&self.layout_digest)
            && self.attachment_digest.as_deref().is_none_or(valid_digest)
    }
}

pub(super) fn valid_boot(value: &str) -> bool {
    uuid::Uuid::parse_str(value).is_ok_and(|id| !id.is_nil() && id.to_string() == value)
}

pub(super) fn valid_sequence(value: &str) -> bool {
    decimal::<u64>(value).is_some_and(|sequence| sequence > 0)
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Query {
    pub major_minor: String,
    expected: Option<Fence>,
    #[serde(default)]
    trackable: bool,
}

impl Query {
    pub fn validate(&self) -> Result<()> {
        require(
            device_number(&self.major_minor).is_some(),
            "InvalidArgument",
            "invalid block major:minor",
        )?;
        if let Some(expected) = &self.expected {
            require(
                expected.valid() && expected.attachment_digest.is_some() == self.trackable,
                "InvalidArgument",
                "invalid expected block layout identity",
            )?;
        }
        Ok(())
    }
}

fn sysfs(dir: &OwnedFd) -> Result<()> {
    require(
        super::sysfs::is_sysfs(dir)?,
        "UnsupportedCapability",
        "block layout requires Linux sysfs",
    )
}

struct BlockTree {
    root: OwnedFd,
    entries: OwnedFd,
}

impl BlockTree {
    fn open() -> Result<Self> {
        let unavailable = |_| err("DependencyUnavailable", "kernel block sysfs is unavailable");
        let root = open(SYSFS, DIRECTORY | OFlags::NOFOLLOW, Mode::empty()).map_err(unavailable)?;
        sysfs(&root)?;
        let entries =
            openat2(&root, "dev/block", DIRECTORY, Mode::empty(), BELOW).map_err(unavailable)?;
        Ok(Self { root, entries })
    }

    fn lookup(&self, device: &str) -> Result<Option<(PathBuf, OwnedFd)>> {
        let link = match readlinkat(&self.entries, device, Vec::new()) {
            Ok(link) => link,
            Err(Errno::NOENT) => return Ok(None),
            Err(error) => return Err(io::Error::from(error).into()),
        };
        let path = Path::new(OsStr::from_bytes(link.as_bytes()));
        let relative = path.strip_prefix("../..").ok().filter(|path| {
            path.starts_with("devices")
                && path
                    .components()
                    .all(|part| matches!(part, Component::Normal(_)))
        });
        let relative = relative.ok_or_else(|| {
            err(
                "HostFailure",
                "block device is outside the kernel device tree",
            )
        })?;
        let dir =
            openat2(&self.root, relative, DIRECTORY, Mode::empty(), BELOW).map_err(|error| {
                if error == Errno::NOENT {
                    err(
                        "Conflict",
                        "block device changed while opening its sysfs entry",
                    )
                } else {
                    io::Error::from(error).into()
                }
            })?;
        Ok(Some((Path::new(SYSFS).join(relative), dir)))
    }

    fn inventory(&self) -> Result<Vec<InventoryRow>> {
        let mut devices = Vec::new();
        for entry in Dir::read_from(&self.entries).map_err(io::Error::from)? {
            let entry = entry.map_err(io::Error::from)?;
            if matches!(entry.file_name().to_bytes(), b"." | b"..") {
                continue;
            }
            require(
                devices.len() < INVENTORY_ROWS,
                "QuotaExceeded",
                "block device inventory exceeds its row limit",
            )?;
            let major_minor = entry.file_name().to_str().map_err(|_| {
                err(
                    "HostFailure",
                    "invalid device number in the kernel block directory",
                )
            })?;
            require(
                entry.file_type() == FileType::Symlink && device_number(major_minor).is_some(),
                "HostFailure",
                "invalid entry in the kernel block directory",
            )?;
            let (path, dir) = self
                .lookup(major_minor)?
                .ok_or_else(|| err("Conflict", "block device disappeared during inventory"))?;
            devices.push(inventory_row(major_minor, &path, &dir)?);
        }
        devices.sort_unstable_by(|first, second| first.name.cmp(&second.name));
        require(
            devices.windows(2).all(|pair| pair[0].name != pair[1].name),
            "Conflict",
            "block device names changed during inventory",
        )?;
        Ok(devices)
    }
}

#[derive(PartialEq, Eq, Serialize)]
struct InventoryRow {
    name: String,
    major_minor: String,
    read_only: bool,
    sectors_512: String,
    logical_block_size: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    disk_sequence: Option<String>,
    #[serde(skip)]
    sysfs_identity: (u64, u64),
}

fn inventory_row(expected_number: &str, path: &Path, dir: &OwnedFd) -> Result<InventoryRow> {
    let major_minor = device(dir)?;
    require(
        major_minor == expected_number,
        "Conflict",
        "block device number changed during inventory",
    )?;
    let name = path
        .file_name()
        .and_then(OsStr::to_str)
        .ok_or_else(|| err("HostFailure", "invalid block device name"))?
        .to_owned();
    let logical_block_size = optional(dir, "queue/logical_block_size")?;
    let disk_sequence = optional(dir, "diskseq")?;
    require(
        logical_block_size
            .as_deref()
            .is_none_or(|value| decimal::<u64>(value).is_some_and(|size| size > 0))
            && disk_sequence.as_deref().is_none_or(valid_sequence),
        "HostFailure",
        "invalid block device attributes",
    )?;
    let inode = fstat(dir).map_err(io::Error::from)?;
    Ok(InventoryRow {
        name,
        major_minor,
        read_only: flag(dir, "ro")?,
        sectors_512: number(dir, "size")?.to_string(),
        logical_block_size,
        disk_sequence,
        sysfs_identity: (inode.st_dev, inode.st_ino),
    })
}

pub(crate) fn validate_inventory(query: &BlockInventoryQuery) -> Result<()> {
    super::sysfs::validate_inventory(query, "block inventory", INVENTORY_ROWS)
}

pub(super) fn inventory(w: &Work, query: &BlockInventoryQuery) -> Result<Value> {
    let boot_id = crate::linux_clock::boot_id()?;
    let tree = BlockTree::open()?;
    let devices = tree.inventory()?;
    let current = BlockTree::open()?;
    require(
        same_directory(&tree.entries, &current.entries)? && devices == current.inventory()?,
        "Conflict",
        "kernel block devices changed during inventory",
    )?;
    if query.limit.is_none() && query.cursor.is_none() {
        return Ok(json!({"devices":devices,"boot_id":boot_id,"observed_at":now()}));
    }

    let index = fstat(&tree.entries).map_err(io::Error::from)?;
    let identities: Vec<_> = devices.iter().map(|row| row.sysfs_identity).collect();
    let digest = sha256(&serde_json::to_vec(&(
        "psios/node.devices/1",
        w.target.reference(),
        &w.task.owner,
        &w.task.spec["delegation_ref"],
        &boot_id,
        (index.st_dev, index.st_ino),
        identities,
        &devices,
    ))?);
    let (devices, next) = inventory_page(&devices, query, &digest, "block inventory")?;
    Ok(
        json!({"devices":devices,"boot_id":boot_id,"observed_at":now(),
              "snapshot_digest":digest,"next_cursor":next}),
    )
}

fn lookup(device: &str) -> Result<(PathBuf, OwnedFd)> {
    BlockTree::open()?
        .lookup(device)?
        .ok_or_else(|| err("NotFound", "block device is absent"))
}

fn optional(dir: &OwnedFd, name: &str) -> Result<Option<String>> {
    match attribute(dir, name) {
        Ok(value) => Ok(Some(value)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn number(dir: &OwnedFd, field: &str) -> Result<u64> {
    decimal(&attribute(dir, field)?).ok_or_else(|| err("HostFailure", "invalid sysfs block number"))
}

fn flag(dir: &OwnedFd, field: &str) -> Result<bool> {
    match attribute(dir, field)?.as_str() {
        "0" => Ok(false),
        "1" => Ok(true),
        _ => Err(err("HostFailure", "invalid sysfs block flag")),
    }
}

fn device(dir: &OwnedFd) -> Result<String> {
    let value = attribute(dir, "dev")?;
    require(
        device_number(&value).is_some(),
        "HostFailure",
        "invalid sysfs device number",
    )?;
    Ok(value)
}

fn take_row(remaining: &mut usize) -> Result<()> {
    require(
        *remaining > 0,
        "QuotaExceeded",
        "block layout exceeds observation row limit",
    )?;
    *remaining -= 1;
    Ok(())
}

fn child(dir: &OwnedFd, name: &CStr) -> io::Result<OwnedFd> {
    openat2(dir, name, DIRECTORY, Mode::empty(), BELOW).map_err(io::Error::from)
}

fn edges(dir: &OwnedFd, relation: &CStr, remaining: &mut usize) -> Result<Vec<String>> {
    let relations = child(dir, relation)?;
    let mut result = Vec::new();
    for entry in Dir::read_from(&relations).map_err(io::Error::from)? {
        let entry = entry.map_err(io::Error::from)?;
        if entry.file_type() != FileType::Symlink {
            continue;
        }
        take_row(remaining)?;
        // The kernel publishes holders and slaves as links to other block devices.
        let peer = openat(&relations, entry.file_name(), DIRECTORY, Mode::empty())
            .map_err(io::Error::from)?;
        sysfs(&peer)?;
        result.push(device(&peer)?);
    }
    result.sort_unstable();
    result.dedup();
    Ok(result)
}

#[derive(PartialEq, Eq, Serialize)]
struct HardwareHint {
    source: &'static str,
    digest: String,
}

fn hardware_hint(dir: &OwnedFd) -> Option<HardwareHint> {
    let device = openat(dir, c"device", DIRECTORY, Mode::empty())
        .ok()
        .filter(|dev| sysfs(dev).is_ok());
    for (source, attr) in [("WWID", "wwid"), ("Serial", "serial")] {
        for root in std::iter::once(dir).chain(device.as_ref()) {
            if let Ok(value) = attribute(root, attr)
                && !value.is_empty()
                && value.len() <= 256
                && value.bytes().all(|byte| (32..127).contains(&byte))
            {
                return Some(HardwareHint {
                    source,
                    digest: sha256(&canonical(&json!([source, value]))),
                });
            }
        }
    }
    None
}

#[derive(PartialEq, Eq, Serialize)]
struct Partition {
    kernel_name: String,
    major_minor: String,
    number: u32,
    start_sectors_512: String,
    size_sectors_512: String,
    read_only: bool,
    holders: Vec<String>,
}

fn partitions(dir: &OwnedFd, remaining: &mut usize) -> Result<Vec<Partition>> {
    let mut parts = Vec::new();
    for entry in Dir::read_from(dir).map_err(io::Error::from)? {
        let entry = entry.map_err(io::Error::from)?;
        let name = entry.file_name();
        if entry.file_type() != FileType::Directory || matches!(name.to_bytes(), b"." | b"..") {
            continue;
        }
        let child = child(dir, name)?;
        let Some(partition_number) = optional(&child, "partition")? else {
            continue;
        };
        take_row(remaining)?;
        parts.push(Partition {
            kernel_name: name.to_string_lossy().into_owned(),
            major_minor: device(&child)?,
            number: decimal(&partition_number)
                .ok_or_else(|| err("HostFailure", "invalid sysfs partition number"))?,
            start_sectors_512: number(&child, "start")?.to_string(),
            size_sectors_512: number(&child, "size")?.to_string(),
            read_only: flag(&child, "ro")?,
            holders: edges(&child, c"holders", remaining)?,
        });
    }
    parts.sort_unstable_by_key(|part| part.number);
    require(
        parts
            .windows(2)
            .all(|pair| pair[0].number != pair[1].number),
        "Conflict",
        "partition numbers changed during observation",
    )?;
    Ok(parts)
}

#[derive(PartialEq, Eq, Serialize)]
struct Layout {
    sysfs_path: PathBuf,
    major_minor: String,
    disk_sequence: String,
    size_sectors_512: String,
    read_only: bool,
    removable: bool,
    logical_block_bytes: u64,
    physical_block_bytes: u64,
    hardware_hint: Option<HardwareHint>,
    holders: Vec<String>,
    backing_devices: Vec<String>,
    partitions: Vec<Partition>,
}

fn disk_sequence(dir: &OwnedFd) -> Result<String> {
    let sequence = optional(dir, "diskseq")?.ok_or_else(|| {
        err(
            "UnsupportedCapability",
            "kernel disk sequence is not exposed",
        )
    })?;
    require(
        valid_sequence(&sequence),
        "HostFailure",
        "invalid kernel disk sequence",
    )?;
    Ok(sequence)
}

fn layout(dir: &OwnedFd, path: PathBuf, expected_device: &str) -> Result<Layout> {
    let dev = device(dir)?;
    require(
        dev == expected_device,
        "Conflict",
        "block device number changed",
    )?;
    require(
        optional(dir, "partition")?.is_none(),
        "InvalidArgument",
        "a whole block device is required",
    )?;
    let mut remaining = LAYOUT_ROWS;
    Ok(Layout {
        sysfs_path: path,
        major_minor: dev,
        disk_sequence: disk_sequence(dir)?,
        size_sectors_512: number(dir, "size")?.to_string(),
        read_only: flag(dir, "ro")?,
        removable: flag(dir, "removable")?,
        logical_block_bytes: number(dir, "queue/logical_block_size")?,
        physical_block_bytes: number(dir, "queue/physical_block_size")?,
        hardware_hint: hardware_hint(dir),
        holders: edges(dir, c"holders", &mut remaining)?,
        backing_devices: edges(dir, c"slaves", &mut remaining)?,
        partitions: partitions(dir, &mut remaining)?,
    })
}

fn same_directory(first: &OwnedFd, second: &OwnedFd) -> Result<bool> {
    let (old, new) = (
        fstat(first).map_err(io::Error::from)?,
        fstat(second).map_err(io::Error::from)?,
    );
    Ok(old.st_dev == new.st_dev && old.st_ino == new.st_ino)
}

fn native_partition(tree: &BlockTree, identity: &str, expected: u64) -> Result<(PathBuf, OwnedFd)> {
    require(
        device_number(identity).is_some(),
        "PreconditionFailed",
        "invalid mounted partition device number",
    )?;
    let (path, directory) = tree
        .lookup(identity)?
        .ok_or_else(|| err("Conflict", "mounted partition disappeared from sysfs"))?;
    require(
        device(&directory)? == identity,
        "Conflict",
        "mounted partition device number changed",
    )?;
    require(
        optional(&directory, "partition")?
            .as_deref()
            .and_then(decimal::<u64>)
            == Some(expected),
        "PreconditionFailed",
        "unexpected native partition number",
    )?;
    Ok((path, directory))
}

pub(super) fn native_backing_disk(state: &str, home: &str) -> Result<Value> {
    let sample = |tree: &BlockTree| -> Result<(Value, [OwnedFd; 3])> {
        let (state_path, state_directory) = native_partition(tree, state, 2)?;
        let (home_path, home_directory) = native_partition(tree, home, 3)?;
        let parent = state_path
            .parent()
            .filter(|parent| Some(*parent) == home_path.parent())
            .ok_or_else(|| {
                err(
                    "PreconditionFailed",
                    "native mounts belong to different disks",
                )
            })?;
        let relative = parent
            .strip_prefix(SYSFS)
            .map_err(|_| err("HostFailure", "native disk is outside sysfs"))?;
        let disk = openat2(&tree.root, relative, DIRECTORY, Mode::empty(), BELOW)
            .map_err(io::Error::from)?;
        let name = parent
            .file_name()
            .and_then(OsStr::to_str)
            .ok_or_else(|| err("HostFailure", "invalid native disk kernel name"))?;
        let capacity = number(&disk, "size")?
            .checked_mul(512)
            .ok_or_else(|| err("HostFailure", "invalid native disk capacity"))?;
        let observed = json!({
            "status": "Observed",
            "kernel_name": name,
            "device": device(&disk)?,
            "disk_sequence": disk_sequence(&disk)?,
            "size_bytes": capacity,
            "logical_block_bytes": number(&disk, "queue/logical_block_size")?,
            "read_only": flag(&disk, "ro")?,
            "state_partition": state,
            "home_partition": home,
        });
        Ok((observed, [disk, state_directory, home_directory]))
    };
    let original = BlockTree::open()?;
    let (first, descriptors) = sample(&original)?;
    let current = BlockTree::open()?;
    let (second, current_descriptors) = sample(&current)?;
    require(
        first == second && same_directory(&original.entries, &current.entries)?,
        "Conflict",
        "native backing disk changed during observation",
    )?;
    for (old, new) in descriptors.iter().zip(&current_descriptors) {
        require(
            same_directory(old, new)?,
            "Conflict",
            "native backing disk or partition was replaced",
        )?;
    }
    Ok(first)
}

pub(super) struct Sample {
    pub(super) fence: Fence,
    pub(super) layout: Value,
    pub(super) mount_namespace_inode: String,
    pub(super) observed_at: String,
}

pub(super) enum Presence {
    Absent,
    SameSequence,
    OtherSequence,
}

pub(super) fn presence(major_minor: &str, expected_sequence: &str) -> Result<Presence> {
    let tree = BlockTree::open()?;
    let first = tree.lookup(major_minor)?;
    let sequence = first
        .as_ref()
        .map(|(_, dir)| disk_sequence(dir))
        .transpose()?;
    let fresh = BlockTree::open()?;
    require(
        same_directory(&tree.entries, &fresh.entries)?,
        "Conflict",
        "kernel block sysfs changed during observation",
    )?;
    let current = fresh.lookup(major_minor)?;
    let ((path, first), (current_path, current), sequence) = match (first, current, sequence) {
        (None, None, None) => return Ok(Presence::Absent),
        (Some(first), Some(current), Some(sequence)) => (first, current, sequence),
        _ => {
            return Err(err(
                "Conflict",
                "block device appeared or went away during observation",
            ));
        }
    };
    require(
        path == current_path
            && same_directory(&first, &current)?
            && device(&first)? == major_minor
            && device(&current)? == major_minor
            && sequence == disk_sequence(&current)?,
        "Conflict",
        "block device changed during identity observation",
    )?;
    Ok(if sequence == expected_sequence {
        Presence::SameSequence
    } else {
        Presence::OtherSequence
    })
}

pub(super) fn sample(major_minor: &str, trackable: bool) -> Result<Sample> {
    let boot_id = crate::linux_clock::boot_id()?;
    let namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let (path, directory) = lookup(major_minor)?;
    let first = layout(&directory, path, major_minor)?;
    let attachment = trackable
        .then(|| attachment::Ownership::capture(&first))
        .transpose()?;
    let (path, reopened) = lookup(major_minor)?;
    require(
        same_directory(&directory, &reopened)? && first == layout(&reopened, path, major_minor)?,
        "Conflict",
        "block layout changed during observation",
    )?;
    let attachment_digest = attachment.map(|proof| proof.confirm(&first)).transpose()?;
    let value = serde_json::to_value(&first)?;
    let fence = Fence {
        boot_id,
        disk_sequence: first.disk_sequence,
        layout_digest: sha256(&canonical(&value)),
        attachment_digest,
    };
    Ok(Sample {
        fence,
        layout: value,
        mount_namespace_inode: namespace.to_string(),
        observed_at: now(),
    })
}

pub(super) fn observe(w: &Work, query: &Query) -> Result<Value> {
    let sample = sample(&query.major_minor, query.trackable)?;
    require(
        query
            .expected
            .as_ref()
            .is_none_or(|expected| expected == &sample.fence),
        "PreconditionFailed",
        "block layout identity or geometry has changed",
    )?;
    Ok(
        json!({"node_ref":w.target.reference(),"source":"LinuxSysfs","fence":sample.fence,"layout":sample.layout,
               "mount_namespace_inode":sample.mount_namespace_inode,"observed_at":sample.observed_at}),
    )
}
