//! Redox argument and result conversions, independent of the syscall transport.
use super::{MAP_ANONYMOUS, PAGE_SIZE};
use syscall::{
    CLOCK_REALTIME, Map, MapFlags, TimeSpec,
    error::{EBADF, EBADFD, EINVAL, ENOMEM, Error, Result},
};

pub(super) fn read(
    fd: i32,
    buf: &mut [u8],
    posix_read: impl FnOnce(usize, &mut [u8]) -> Result<usize>,
) -> Result<usize> {
    let fd = usize::try_from(fd).map_err(|_| Error::new(EBADF))?;
    posix_read(fd, buf)
}

pub(super) fn write(
    fd: i32,
    buf: &[u8],
    posix_write: impl FnOnce(usize, &[u8]) -> Result<usize>,
) -> Result<usize> {
    let fd = usize::try_from(fd).map_err(|_| Error::new(EBADFD))?;
    posix_write(fd, buf)
}

pub(super) fn gettimeofday(
    clock_gettime: impl FnOnce(usize, &mut TimeSpec) -> Result<usize>,
) -> Result<(i64, i32)> {
    let mut time = TimeSpec::default();
    clock_gettime(CLOCK_REALTIME, &mut time)?;
    Ok((time.tv_sec, time.tv_nsec / 1000))
}

pub(super) fn round_up_to_page_size(val: usize) -> Option<usize> {
    val.checked_add(PAGE_SIZE)
        .map(|val| (val - 1) / PAGE_SIZE * PAGE_SIZE)
}

pub(super) fn map_length(len: usize) -> Result<usize> {
    if len == 0 {
        return Err(Error::new(EINVAL));
    }
    round_up_to_page_size(len).ok_or_else(|| Error::new(ENOMEM))
}

pub(super) fn mmap(
    address: usize,
    len: usize,
    prot: i32,
    flags: i32,
    fildes: i32,
    off: i64,
) -> Result<(usize, Map)> {
    let map = Map {
        offset: off as usize,
        size: map_length(len)?,
        flags: MapFlags::from_bits_truncate(((prot as usize) << 16) | ((flags as usize) & 0xFFFF)),
        address,
    };
    let fd = if flags & MAP_ANONYMOUS == MAP_ANONYMOUS {
        usize::MAX
    } else {
        fildes as usize
    };
    Ok((fd, map))
}
