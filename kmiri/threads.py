"""Map the assembly/TLS and process-server handoffs of native pthreads to the bootstrap."""
from pathlib import Path


def prepare_threads(dst, abi, edit, instrument):
    def region(path, start, stop, replacement):
        text = path.read_text()
        i = text.index(start)
        j = text.index(stop, i)
        edit(path, text[i:j], replacement)

    transport = abi / "src/kmiri.rs"
    region(transport, "// One thread per test", "pub fn scalar",
           (Path(__file__).parent / "thread_transport.rs").read_text() + "\n")
    edit(transport, "send(nr, &[lock_address(addr), FUTEX_WAKE, count, 0, 0])", "wake(addr, count)")
    edit(transport, "(0xfffd, []) =>", "(0xfffa, [_]) | (0xfffb, [_, _]) | (0xfffd, []) =>")
    pthread = dst / "src/pthread/mod.rs"
    tcb = dst / "src/ld_so/tcb.rs"
    sys = dst / "redox-rt/src/sys.rs"
    runtime = dst / "src/kmiri.rs"
    stdio = dst / "src/header/stdio/default.rs"
    # These statics use the process's allocation, even on a worker.
    for path, name in [
        (dst / "redox-rt/src/lib.rs", "pub static FILETABLE:"),
        (dst / "redox-rt/src/signal.rs", "pub(crate) static PROC_CONTROL_STRUCT:"),
        (dst / "src/platform/redox/mod.rs", "static CLONE_LOCK:"),
        (dst / "src/platform/redox/path.rs", "static CWD:"),
        (sys, "static UMASK:"), (stdio, "pub static mut stdout:"),
        (pthread, "static OS_TID_TO_PTHREAD:"),
        (dst / "src/header/pthread/tls.rs", "static KEYS:"),
    ]:
        prefix = "" if "#[thread_local]\n" + name in path.read_text() else "#[thread_local]\n"
        edit(path, name, prefix + '#[unsafe(link_section = ".kmiri_process")]\n' + name)
    edit(stdio, "let stream = GlobalFile::new(1, constants::F_NORD);",
         "let stream = alloc::boxed::Box::new(GlobalFile::new(1, constants::F_NORD));")
    # KMiri holds TLS in separate interpreter allocations. Keep relibc's TCB
    # layout and constructor, replacing just the page backing and activation.
    region(tcb, "        let page_size = Sys::getpagesize();", "        ptr::write(",
           """        assert_eq!(size, 0);
        let tcb_ptr = alloc::boxed::Box::into_raw(alloc::boxed::Box::<Self>::new_uninit()).cast::<Self>();
""")
    edit(tcb, "tls_end: tls.as_mut_ptr().add(tls.len()),", "tls_end: ptr::null_mut(),")
    edit(tcb, "tls_len: tls.len(),", "tls_len: 0,")
    edit(tcb, "tcb_len: tcb_page.len(),", "tcb_len: mem::size_of::<Self>(),")
    region(runtime, "    use redox_rt::{RtTcb", "    assert!(!TLS_ACTIVATED",
           """    use redox_rt::TLS_ACTIVATED;
    let p = unsafe { crate::ld_so::tcb::Tcb::new(0) }.unwrap() as *mut crate::ld_so::tcb::Tcb;
""")
    edit(runtime, "    generic_rt::KMIRI_TCB.set(core::ptr::null_mut());",
         """    generic_rt::KMIRI_TCB.set(core::ptr::null_mut());
    unsafe { drop(alloc::boxed::Box::from_raw(p)) };""")
    edit(runtime, "        let files = current_filetable();",
         "        unsafe { crate::pthread::init() };\n        let files = current_filetable();")

    # Retain mmap, the startup mutex and native new_thread_shim. The closure
    # is a new thread's entry point, never a process fork continuation.
    region(pthread, "    let stack_end = unsafe { stack_base.add(stack_size)", "    core::mem::forget(stack_raii);",
           """    let tcb = ptr::from_mut(new_tcb);
    let sync = ptr::from_ref(synchronization_mutex);
    let tid = kmiri_user::clone(0xfffc, [0; 6], None, move || unsafe {
        new_thread_shim(start_routine, arg, tcb, sync)
    });
    if tid < 0 {
        unsafe { drop(alloc::boxed::Box::from_raw(tcb)) };
        return Err(Errno((-tid) as i32));
    }
""")
    edit(pthread, "    let _ = synchronization_mutex.lock();",
         """    let _guard = synchronization_mutex.lock();
    let os_tid = unsafe { (*tcb).pthread.os_tid.get().read() };""")
    edit(pthread, "ForceSendSync(new_tcb)", "ForceSendSync(tcb)")
    edit(pthread, "Ok(&raw const new_tcb.pthread as *mut _)",
         "Ok(unsafe { &raw mut (*tcb).pthread }.cast())")
    # Publish the allocation pointer passed by the creator. A pointer
    # reborrowed from the temporary &mut Tcb is invalidated by setup writes.
    edit(pthread, "    let tcb = unsafe { tcb.as_mut() }",
         "    let raw_tcb = tcb;\n    let tcb = unsafe { tcb.as_mut() }")
    region(pthread, "        // `thr_fd`", "    }\n\n    #[cfg(all())]\n    let procmask",
           """        use core::sync::atomic::Ordering;
        redox_rt::TLS_ACTIVATED.store(true, Ordering::Relaxed);
        generic_rt::KMIRI_TCB.set(raw_tcb.cast());
        #[thread_local]
        #[unsafe(link_section = ".kmiri_process")]
        static NEXT: AtomicUsize = AtomicUsize::new(32);
        let fd = syscall::UPPER_FDTBL_TAG | NEXT.fetch_add(1, Ordering::Relaxed);
        let proc = syscall::UPPER_FDTBL_TAG | syscall::GlobalSchemes::Proc as usize;
        let handle = syscall::dup_into(proc, fd, b"cur-context").unwrap();
        unsafe { *tcb.os_specific.thr_fd.get() = Some(redox_rt::proc::FdGuard::new(handle).to_upper().unwrap()) };
""")
    region(pthread, "    let status_fd = {", "    if this.flags.load",
           """    drop(unsafe { (*RtTcb::current().thr_fd.get()).take() });

""")
    region(pthread, "        redox_rt::thread::exit_this_thread_inner", "\n}\n\nunsafe fn dealloc_thread",
           """        Sys::munmap(stack_base.cast(), stack_size).unwrap();
        kmiri_user::syscall(0xffff, &[]);
        panic!("thread exit returned");
    }""")
    region(pthread, "            loop {\n                match syscall::funmap(tcb", "        }\n    }\n}\npub const SIGRT_RLCT_CANCEL",
           """            drop(alloc::boxed::Box::from_raw(tcb));
""")
    # The bootstrap process service returns the PID and encoded wait status.
    region(sys, "    wrapper(true, false, || {\n        this_proc_call_ro(\n            unsafe { plain::as_mut_bytes(status) },",
           "\n}\npub fn posix_kill_thread", """    if !matches!(call, ProcCall::Waitpid) || pid == 0 {
        return Err(Error::new(syscall::ENOSYS));
    }
    wrapper(true, false, || {
        let packed = unsafe { syscall::syscall2(0xfffb, pid, flags.contains(WaitFlags::WNOHANG) as usize)? };
        *status = packed >> 32;
        Ok(packed & 0xffff_ffff)
    })""")
    edit(sys, """this_proc_call(
            CallFlags::empty(),
            &[ProcCall::Exit as u64, (status & 0xFF) as u64],
        )""", "unsafe { syscall::syscall1(0xfffa, status as usize) }")
    region(sys, "            syscall::syscall5(\n                syscall::SYS_FUTEX,\n                addr as usize,\n                syscall::FUTEX_WAIT,",
           "\n        }\n        .map(|_| ())", """            assert!(deadline.is_none());
            syscall::kmiri_wait(addr, val)""")
    edit(abi / "src/lib.rs", "mod kmiri;", "mod kmiri;\npub use kmiri::wait as kmiri_wait;")
    calls = abi / "src/call.rs"
    region(calls, "    unsafe {\n        syscall2(\n            SYS_NANOSLEEP,", "\n}",
           "    crate::kmiri::sleep(req, rem)")
    instrument(dst / "src/header/pthread/mod.rs", "pthread", ["pthread_create", "pthread_join"])
    instrument(dst / "src/header/sys_wait/mod.rs", "sys_wait", ["waitpid"])
    instrument(dst / "src/header/unistd/mod.rs", "unistd", ["usleep", "_exit"])
