//! User-side transport for synchronous Redox calls. The bootstrap maps one
//! writable page per address space. Keep paths and bytes away from the code
//! and scheme packet slots at the beginning of that page.
use crate::{Error, Result, *};
use kmiri_user::{UPtr, syscall};

const META: usize = 0x1680;
const DATA: usize = 0x1700;
const CAP: usize = 0x2000 - DATA;

fn send(nr: usize, args: &[usize]) -> Result<usize> {
    Error::demux(syscall(nr, args) as usize)
}

fn input(bytes: &[u8]) -> Result<usize> {
    if bytes.len() > CAP {
        return Err(Error::new(E2BIG));
    }
    for (i, b) in bytes.iter().enumerate() {
        UPtr::<u8>::new(DATA).at(i).store(*b);
    }
    Ok(DATA)
}

pub fn write(fd: usize, bytes: &[u8]) -> Result<usize> {
    send(SYS_WRITE, &[fd, input(bytes)?, bytes.len()])
}

pub fn read(fd: usize, bytes: &mut [u8]) -> Result<usize> {
    // FileBufReader uses an 8 KiB buffer and handles short reads.
    let len = bytes.len().min(CAP);
    let n = send(SYS_READ, &[fd, DATA, len])?;
    assert!(n <= len);
    for (i, b) in bytes[..n].iter_mut().enumerate() {
        *b = UPtr::<u8>::new(DATA).at(i).load();
    }
    Ok(n)
}

pub fn open(fd: usize, out: usize, path: &str, flags: usize, fcntl: usize) -> Result<usize> {
    send(
        SYS_OPENAT_INTO2,
        &[
            fd,
            input(path.as_bytes())?,
            path.len() | (fcntl & O_FCNTL_MASK),
            flags,
            out,
        ],
    )
}

pub fn time(clock: usize, tp: &mut TimeSpec) -> Result<usize> {
    let n = send(SYS_CLOCK_GETTIME, &[clock, DATA])?;
    tp.tv_sec = UPtr::<i64>::new(DATA).load();
    tp.tv_nsec = UPtr::<i32>::new(DATA + core::mem::offset_of!(TimeSpec, tv_nsec)).load();
    Ok(n)
}

pub fn map(fd: usize, map: &Map) -> Result<usize> {
    let p = UPtr::<usize>::new(DATA);
    p.field::<usize>(core::mem::offset_of!(Map, offset))
        .store(map.offset);
    p.field::<usize>(core::mem::offset_of!(Map, size))
        .store(map.size);
    p.field::<usize>(core::mem::offset_of!(Map, address))
        .store(map.address);
    p.field::<usize>(core::mem::offset_of!(Map, flags))
        .store(map.flags.bits());
    send(SYS_FMAP, &[fd, DATA, core::mem::size_of::<Map>()])
}

pub unsafe fn call(
    fd: usize,
    ptr: *const u8,
    len: usize,
    flags: CallFlags,
    meta: &[u64],
) -> Result<usize> {
    assert!(meta.len() <= 3);
    for (i, &word) in meta.iter().enumerate() {
        UPtr::<u64>::new(META).at(i).store(word);
    }
    if len != 0 {
        assert_eq!(flags, CallFlags::WRITE);
        // SAFETY: raw_call's input is a readable payload for WRITE.
        input(unsafe { core::slice::from_raw_parts(ptr, len) })?;
    }
    send(SYS_CALL, &[fd, DATA, len, flags.bits() | meta.len(), META])
}

// One thread per test process. Preserve the identity of each private lock
// across wakeups. A waiting peer would need shared user memory and is not
// supported by this synchronous transport.
#[thread_local]
static LOCKS: core::cell::Cell<[usize; 32]> = core::cell::Cell::new([0; 32]);

fn lock_address(addr: usize) -> usize {
    assert_ne!(addr, 0);
    let mut keys = LOCKS.get();
    let slot = keys
        .iter()
        .position(|&k| k == addr || k == 0)
        .expect("too many user locks");
    keys[slot] = addr;
    LOCKS.set(keys);
    0x1600 + slot * 4
}

pub fn scalar(nr: usize, args: &[usize]) -> Result<usize> {
    match (nr, args) {
        (SYS_FUTEX, &[addr, FUTEX_WAKE, count, 0, 0]) => {
            send(nr, &[lock_address(addr), FUTEX_WAKE, count, 0, 0])
        }
        // Raw ABI callers already supply a Redox virtual address. Typed
        // slice writes go through write() and input() instead.
        (SYS_WRITE, [_, _, _]) => {
            unsafe extern "Rust" {
                fn miri_write_to_stderr(bytes: &[u8]);
            }
            unsafe { miri_write_to_stderr(b"[user-abi] syscall::syscall3\n") };
            send(nr, args)
        }
        // Only the architecture handoff in fork_impl uses this bootstrap request.
        (0xfffd, []) => send(nr, args),
        (SYS_CLOSE, [_]) | (SYS_FUNMAP, [_, _]) | (SYS_FCNTL, [_, _, _]) => send(nr, args),
        (SYS_DUP_INTO, &[fd, _, 0, out]) => send(nr, &[fd, DATA, 0, out]),
        _ => panic!("unsupported relibc syscall {nr}"),
    }
}

pub fn dup(fd: usize, out: usize, buf: &[u8]) -> Result<usize> {
    send(SYS_DUP_INTO, &[fd, input(buf)?, buf.len(), out])
}
