//! Each test process currently runs one Rust user flow. Its interpreter
//! thread owns the TCB and errno. Never publish a pointer to a kernel static.
pub fn with_runtime(f: impl FnOnce()) {
    use core::sync::atomic::Ordering;
    use redox_rt::{RtTcb, TLS_ACTIVATED, Tcb};
    let mut tcb = Tcb {
        tls_end: core::ptr::null_mut(),
        tls_len: 0,
        tcb_ptr: core::ptr::null_mut(),
        tcb_len: core::mem::size_of::<Tcb>(),
        os_specific: RtTcb::default(),
    };
    let p = &raw mut tcb;
    tcb.tcb_ptr = p;
    assert!(!TLS_ACTIVATED.swap(true, Ordering::Relaxed));
    generic_rt::KMIRI_TCB.set(p.cast());
    assert_eq!(crate::platform::ERRNO.get(), 0);
    f();
    TLS_ACTIVATED.store(false, Ordering::Relaxed);
    generic_rt::KMIRI_TCB.set(core::ptr::null_mut());
}

// The bootstrap passes real capabilities in the upper table. Adopt them via
// the same binary file-table refresh and CWD code as native relibc startup.
pub fn with_files((context, table): (usize, usize), root: Option<usize>, f: impl FnOnce()) {
    use crate::platform::sys::path;
    use redox_rt::{current_filetable, proc::FdGuard};
    use syscall::UPPER_FDTBL_TAG;
    with_runtime(|| {
        let upper = |fd| {
            assert_ne!(fd & UPPER_FDTBL_TAG, 0);
            FdGuard::new(fd).to_upper().unwrap()
        };
        // The proc context capability supplies the native mutex owner ID.
        let thread = redox_rt::RtTcb::current().thr_fd.get();
        unsafe {
            *thread = Some(upper(context));
        }
        let files = current_filetable();
        files.init_from_fd(upper(table)).unwrap();
        if let Some(fd) = root {
            path::set_cwd_manual(path::to_cwd_path("/scheme/disk").unwrap(), upper(fd)).unwrap();
        }
        crate::header::stdio::kmiri_stdout(f);
        if root.is_some() {
            path::kmiri_clear_cwd();
        }
        drop(unsafe { (*redox_rt::RtTcb::current().thr_fd.get()).take() });
        drop(files.take());
        *files.inner.lock() = redox_rt::sys::FdTblInner::new();
    });
}

pub(crate) fn trace(message: &[u8]) {
    unsafe extern "Rust" {
        fn miri_write_to_stderr(bytes: &[u8]);
    }
    unsafe { miri_write_to_stderr(message) };
}

pub(crate) fn info(args: core::fmt::Arguments<'_>) {
    trace(alloc::format!("{args}\n").as_bytes());
}

// ACID exercises the raw Redox syscall ABI. Its address is deliberately
// unmapped and must never be turned into a Rust slice by unistd::write.
pub mod raw {
    pub use syscall::{EFAULT, Error, SYS_WRITE, syscall3};
}

// A KMiri child starts on a fresh interpreter stack. Capture only Copy state
// that the child owns (user addresses and descriptor numbers, not references).
pub fn fork(table: fn() -> (usize, usize), child: impl FnOnce(i32) + Copy + 'static) -> i32 {
    use crate::header::unistd;
    use redox_rt::proc::KMIRI_FORK;

    let start = move |mask| {
        let errno = crate::platform::ERRNO.get();
        kmiri_user::clone(0xfffd, [0; 6], None, move || {
            with_files(table(), None, || {
                redox_rt::signal::set_sigmask(Some(mask), None).unwrap();
                crate::platform::ERRNO.set(errno);
                // KMiri enters this continuation only for the child's zero
                // result at the parent's saved fork label.
                trace(b"[relibc] fork::child\n");
                child(unistd::kmiri_fork_return(0));
            });
            kmiri_user::syscall(0xffff, &[]);
            panic!("fork child exit returned");
        }) as usize
    };
    assert!(
        KMIRI_FORK
            .replace(Some(alloc::boxed::Box::new(start)))
            .is_none()
    );
    let pid = unsafe { unistd::fork() };
    drop(KMIRI_FORK.take());
    pid
}
