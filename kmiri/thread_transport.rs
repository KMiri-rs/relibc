// Map interpreter-side atomics to shared Redox futex generation words.
// Read the generation before checking the actual lock. A concurrent wake
// either changes the generation or finds the kernel waiter.
fn lock_address(addr: usize) -> usize {
    assert_ne!(addr, 0);
    for i in 0..64 {
        let key = UPtr::<usize>::new(0x1300 + i * 8);
        let old = key.compare_exchange(0, addr);
        if old == 0 || old == addr {
            return 0x1600 + i * 4;
        }
    }
    panic!("too many concurrent user locks")
}

pub unsafe fn wait(addr: *mut u32, expected: u32) -> Result<usize> {
    let slot = lock_address(addr.addr());
    let generation = UPtr::<u32>::new(slot).atomic_load();
    let word = unsafe { &*addr.cast::<core::sync::atomic::AtomicU32>() };
    if word.load(core::sync::atomic::Ordering::Acquire) != expected {
        return Err(Error::new(EAGAIN));
    }
    send(SYS_FUTEX, &[slot, FUTEX_WAIT, generation as usize, 0, 0])
}

pub fn sleep(req: &TimeSpec, rem: &mut TimeSpec) -> Result<usize> {
    let ns = core::mem::offset_of!(TimeSpec, tv_nsec);
    UPtr::<i64>::new(DATA).store(req.tv_sec);
    UPtr::<i32>::new(DATA + ns).store(req.tv_nsec);
    let result = send(SYS_NANOSLEEP, &[DATA, DATA + 32]);
    if result.is_ok() || matches!(result, Err(Error { errno: EINTR })) {
        rem.tv_sec = UPtr::<i64>::new(DATA + 32).load();
        rem.tv_nsec = UPtr::<i32>::new(DATA + 32 + ns).load();
    }
    result
}

fn wake(addr: usize, count: usize) -> Result<usize> {
    let slot = lock_address(addr);
    let word = UPtr::<u32>::new(slot);
    loop {
        let old = word.atomic_load();
        if word.compare_exchange(old, old.wrapping_add(1)) == old {
            break;
        }
    }
    send(SYS_FUTEX, &[slot, FUTEX_WAKE, count, 0, 0])
}
