//! Bounded reads of the Linux kernel's loaded module table.
use super::sysfs;
use crate::{Result, err, host::Work, linux_clock, linux_proc, now, require};
use psios_api::{DeviceInventoryQuery, MAX_KERNEL_MODULE_INVENTORY_ROWS, sha256};
use rustix::{fd::OwnedFd, fs::fstat};
use serde::Serialize;
use serde_json::{Value, json};
use std::{fs, io, os::unix::fs::MetadataExt};

pub(crate) const TOOL: &str = "node.kernel_modules";
pub(crate) const FORMAT: u32 = crate::storage::files::CONDITIONAL_WRITE_FORMAT + 1;
const MODULES: usize = MAX_KERNEL_MODULE_INVENTORY_ROWS as usize;
const USED_BY: usize = 128;
const TABLE_BYTES: usize = 256 * 1024;

#[derive(Debug, PartialEq, Serialize)]
struct LoadedModule<'a> {
    name: &'a str,
    size_bytes: u64,
    reference_count: Option<i32>,
    used_by: Option<Vec<&'a str>>,
    permanent: Option<bool>,
    state: &'a str,
}

fn module_name(name: &str) -> bool {
    (1..=64).contains(&name.len())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

fn parse_line(line: &str) -> Option<LoadedModule<'_>> {
    let mut fields = line.split_ascii_whitespace();
    let name = fields.next().filter(|name| module_name(name))?;
    let size_bytes = fields.next()?.parse::<u64>().ok()?;
    let refs = fields.next()?;
    let users = fields.next()?;
    let state = fields
        .next()
        .filter(|state| matches!(*state, "Loading" | "Live" | "Unloading"))?;
    // The remaining columns include the kernel address and optional taint flags.
    fields.next()?;
    let (reference_count, used_by, permanent) = if refs == "-" && users == "-" {
        (None, None, None)
    } else {
        let reference_count = refs.parse::<i32>().ok().filter(|count| *count >= -1)?;
        let mut used_by = Vec::new();
        let mut permanent = false;
        if users != "-" {
            for user in users.strip_suffix(',')?.split(',') {
                if user == "[permanent]" && !permanent {
                    permanent = true;
                    continue;
                }
                if permanent || used_by.len() >= USED_BY || !module_name(user) {
                    return None;
                }
                used_by.push(user);
            }
            used_by.sort_unstable();
            if used_by.windows(2).any(|pair| pair[0] == pair[1]) {
                return None;
            }
        }
        (Some(reference_count), Some(used_by), Some(permanent))
    };
    Some(LoadedModule {
        name,
        size_bytes,
        reference_count,
        used_by,
        permanent,
        state,
    })
}

fn scan(input: &str) -> Result<Vec<LoadedModule<'_>>> {
    let mut modules = Vec::new();
    for line in input.lines() {
        require(
            modules.len() < MODULES,
            "QuotaExceeded",
            "kernel module inventory exceeds 512 entries",
        )?;
        modules.push(
            parse_line(line).ok_or_else(|| err("HostFailure", "invalid procfs module record"))?,
        );
    }
    modules.sort_unstable_by_key(|module| module.name);
    require(
        modules.windows(2).all(|pair| pair[0].name != pair[1].name),
        "Conflict",
        "the kernel module table changed during observation",
    )?;
    Ok(modules)
}

fn read_table(root: &OwnedFd) -> Result<String> {
    linux_proc::text(root, "modules", TABLE_BYTES).map_err(|error| match error.kind() {
        io::ErrorKind::NotFound | io::ErrorKind::Unsupported => err(
            "UnsupportedCapability",
            "verified procfs module table is unavailable",
        ),
        _ => error.into(),
    })
}

pub(crate) fn validate_inventory(query: &DeviceInventoryQuery) -> Result<()> {
    sysfs::validate_inventory(query, "kernel module inventory", MODULES)
}

pub(super) fn observe(work: &Work, query: &DeviceInventoryQuery) -> Result<Value> {
    let mount_namespace = fs::metadata("/proc/self/ns/mnt")?.ino();
    let root = linux_proc::root()?;
    let identity = fstat(&root).map_err(io::Error::from)?;
    let boot_id = linux_clock::boot_id_in(&root)?;
    let kernel_release = linux_proc::kernel_release(&root)?;
    let input = read_table(&root)?;
    let modules = scan(&input)?;

    let current = linux_proc::root()?;
    let after = fstat(&current).map_err(io::Error::from)?;
    require(
        (identity.st_dev, identity.st_ino) == (after.st_dev, after.st_ino)
            && linux_clock::boot_id_in(&current)? == boot_id
            && fs::metadata("/proc/self/ns/mnt")?.ino() == mount_namespace
            && scan(&read_table(&current)?)? == modules,
        "Conflict",
        "the kernel module table changed during observation",
    )?;

    let digest = sha256(&serde_json::to_vec(&(
        "psios/node.kernel_modules/1",
        work.target.reference(),
        &work.task.owner,
        &work.task.spec["delegation_ref"],
        &boot_id,
        &kernel_release,
        mount_namespace,
        (identity.st_dev, identity.st_ino),
        &modules,
    ))?);
    let (page, cursor) =
        sysfs::inventory_page(&modules, query, &digest, "kernel module inventory")?;
    Ok(json!({"boot_id": boot_id, "kernel_release": kernel_release,
              "mount_namespace_inode": mount_namespace.to_string(), "observed_at": now(),
              "modules": page, "snapshot_digest": digest, "next_cursor": cursor}))
}

#[cfg(test)]
mod tests {
    use super::{parse_line, scan};

    #[test]
    fn parse_unload_support_and_module_users_without_disclosing_addresses() {
        let ext4 = parse_line("ext4 102400 2 overlay,bridge, Live 0xffffffffc0123000 (O)").unwrap();
        assert_eq!(ext4.used_by.unwrap(), ["bridge", "overlay"]);
        assert_eq!(ext4.reference_count, Some(2));
        let fixed = parse_line("ext4 102400 - - Live 0x0000000000000000").unwrap();
        assert!(fixed.used_by.is_none() && fixed.reference_count.is_none());
        let permanent = parse_line("ext4 102400 0 [permanent], Live 0x0").unwrap();
        assert_eq!(permanent.permanent, Some(true));
        assert!(permanent.used_by.unwrap().is_empty());
        assert!(parse_line("ext4 102400 1 bridge,, Live 0x00000000").is_none());
        assert!(parse_line("ext4 102400 - bridge, Live 0x00000000").is_none());
        assert!(parse_line("../ext4 102400 0 - Live 0x00000000").is_none());
        assert!(scan("ext4 102400 0 - Live 0x0\next4 102400 0 - Live 0x0\n").is_err());
    }
}
