"""Build an isolated MIR library from the checked-out Redox libc and runtime."""
from pathlib import Path
import os
import re
import shutil
import sys
import tomllib

adapter = Path(__file__).resolve().parent
src = adapter.parent
kernel = src.parent
programs = kernel.parent / "user-programs"
work = Path(sys.argv[1]).resolve()
dst = work / "relibc"
abi = dst / "syscall"


def edit(path, old, new):
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"expected one occurrence of {old!r} in {path}")
    path.write_text(text.replace(old, new))


# Do not change target_os for the interpreter, kernel or other dependencies.
# Only the staged libc is a Redox user library. It exports Rust paths, not
# global C symbols, and shares the enclosing program's allocator and panic ABI.
for name in ("src", "generic-rt", "redox-rt", "redox-ioctl"):
    shutil.copytree(src / name, dst / name)
for path in dst.rglob("*.rs"):
    text = path.read_text()
    text = text.replace('target_os = "linux"', "any()").replace('target_os = "redox"', "all()")
    text = text.replace("#[unsafe(no_mangle)]", "#[allow(non_snake_case)]")
    # KMiri's newer nightly has removed the old abort intrinsic.
    text = re.sub(r'(?:core::)?intrinsics::abort\(\)', 'panic!("relibc abort")', text)
    path.write_text(text)
for name in ("header/stdlib/mod.rs", "start.rs"):
    edit(dst / "src" / name, "intrinsics, ", "")
# The kernel boots first. Do not run the ELF loader's constructor in the kernel.
edit(dst / "src/start.rs", '#[unsafe(link_section = ".init_array")]', "")
lib = dst / "src/lib.rs"
text = lib.read_text().split("#[cfg(not(test))]")[0]
text = text.replace("#![feature(alloc_error_handler)]", "").replace("#![feature(lang_items)]", "")
lib.write_text(text.replace("#[global_allocator]", "").replace("#![feature(c_variadic)]", "")
               + "\npub mod kmiri;\n")
shutil.copy(adapter / "runtime.rs", dst / "src/kmiri.rs")
# The kernel and user library link the same log crate. Its global filter
# belongs to the kernel, so send user TODO messages to the user trace sink.
macros = dst / "src/macros.rs"
for line in macros.read_text().splitlines():
    if 'log::info!("TODO' in line:
        args = line.strip().removeprefix("log::info!(").removesuffix(")")
        edit(macros, line.strip(), f"$crate::kmiri::info(format_args!({args}))")
# One user flow per process. Both the generator and its lazy distribution
# must belong to that process, including on the second bootstrap.
stdlib = dst / "src/header/stdlib/mod.rs"
for item in ("static mut RNG:", "static RNG_SAMPLER:"):
    edit(stdlib, item, "#[thread_local]\n" + item)
rt = dst / "redox-rt/src/lib.rs"
edit(rt, "core_intrinsics, ", "thread_local, ")
edit(rt, "pub static TLS_ACTIVATED:", "#[thread_local]\npub static TLS_ACTIVATED:")
# The bootstrap has no process manager or native assembly stack. Replace
# only the architecture handoff, after the native signal mask snapshot.
proc = dst / "redox-rt/src/proc.rs"
edit(proc, """    let pid = unsafe {
        Error::demux(__relibc_internal_fork_wrapper(
            core::ptr::from_ref::<ForkArgs>(args) as usize,
        ))?
    };""", """    if !matches!(args, ForkArgs::Managed) {
        return Err(Error::new(syscall::ENOSYS));
    }
    let pid = unsafe { syscall::syscall0(0xfffd)? };""")
edit(dst / "src/platform/redox/mod.rs", "static CLONE_LOCK:", "#[thread_local]\nstatic CLONE_LOCK:")
edit(dst / "redox-rt/src/signal.rs", "pub(crate) static PROC_CONTROL_STRUCT:",
     "#[thread_local]\npub(crate) static PROC_CONTROL_STRUCT:")
generic = dst / "generic-rt/src/lib.rs"
edit(generic, "#![no_std]", "#![no_std]\n#![feature(thread_local)]")
edit(generic, "pub unsafe fn current_ptr() -> Option<*mut Self> {",
     "pub unsafe fn current_ptr() -> Option<*mut Self> {\n"
     "        let p = KMIRI_TCB.get().cast::<Self>();\n"
     "        (!p.is_null()).then_some(p)\n    }\n"
     "    pub unsafe fn native_current_ptr() -> Option<*mut Self> {")
with generic.open("a") as f:
    f.write("\n#[thread_local]\npub static KMIRI_TCB: core::cell::Cell<*mut u8> = core::cell::Cell::new(core::ptr::null_mut());\n")

# Single-thread test processes have separate global state. Existing native
# accessors use a static lifetime. No references may leave the owning flow.
edit(rt, "pub static FILETABLE:", "#[thread_local]\npub static FILETABLE:")
edit(rt, "    &FILETABLE", "    unsafe { &*(&raw const FILETABLE) }")
edit(dst / "redox-rt/src/sys.rs", "static UMASK:", "#[thread_local]\nstatic UMASK:")
cwd = dst / "src/platform/redox/path.rs"
edit(cwd, "static CWD:", "#[thread_local]\nstatic CWD:")
edit(cwd, "let guard = CWD.read();\n\n    if guard.as_ref().is_none()",
     "let guard = unsafe { &*(&raw const CWD) }.read();\n\n    if guard.as_ref().is_none()")
with cwd.open("a") as f:
    f.write("\npub(crate) fn kmiri_clear_cwd() { drop(CWD.write().take()); }\n")

# Stage a user-only copy of the kernel ABI. All unsupported calls fail before
# they can enter host assembly. Pointer arguments cross at typed boundaries.
shutil.copytree(kernel / "syscall/src", abi / "src")
shutil.copy(kernel / "syscall/Cargo.toml", abi)
edit(abi / "Cargo.toml", 'version = "0.10.0"', 'version = "0.10.1"')
edit(abi / "Cargo.toml", "[dependencies]", f'[dependencies]\nkmiri-user = {{ path = "{programs}/kmiri-user" }}')
shutil.copy(adapter / "transport.rs", abi / "src/kmiri.rs")
threaded = os.environ.get("REDOX_KMIRI_CASE", "").startswith("relibc/pthread/")
if not threaded:
    edit(abi / "src/lib.rs", "#![allow(unexpected_cfgs)]",
         "#![feature(thread_local)]\n#![allow(unexpected_cfgs)]")
with (abi / "src/lib.rs").open("a") as f:
    f.write("\nmod kmiri;\n")
arch = abi / "src/arch/x86_64.rs"
s = arch.read_text()
begin = s.index('macro_rules! syscall')
end = s.index('#[derive', begin)
s = s[:begin] + '''
macro_rules! scalar {
    ($name:ident $(, $arg:ident)*) => {
        pub unsafe fn $name(nr: usize, $($arg: usize),*) -> crate::Result<usize> {
            crate::kmiri::scalar(nr, &[$($arg),*])
        }
    };
}
scalar!(syscall0);
scalar!(syscall1, a);
scalar!(syscall2, a, b);
scalar!(syscall3, a, b, c);
scalar!(syscall4, a, b, c, d);
scalar!(syscall5, a, b, c, d, e);

''' + s[end:]
arch.write_text(s)
calls = abi / "src/call.rs"
s = calls.read_text().replace("use core::mem;", "")
for name, invocation in {
    "write": "write(fd, buf)", "read": "read(fd, buf)",
    "clock_gettime": "time(clock, tp)", "fmap": "map(fd, map)",
    "openat_into": "open(fd, out, path.as_ref(), flags, fcntl_flags)",
}.items():
    begin = s.index("{", s.index("fn " + name + "("))
    end = s.index("\n}", begin)
    s = s[:begin] + "{\n    crate::kmiri::" + invocation + s[end:]
begin = s.index("        unsafe {", s.index("impl Call for usize"))
end = s.index("\n    }", begin)
s = s[:begin] + "        unsafe { crate::kmiri::call(*self, payload_ptr, len, flags, metadata) }" + s[end:]
calls.write_text(s)

manifest = (src / "Cargo.toml").read_text().replace('["staticlib"]', '["rlib"]')
manifest = re.sub(r'members = \[.*?\]\n', 'members = ["redox-rt","generic-rt","redox-ioctl","syscall"]\n', manifest, flags=re.S)
# Apply nightly API changes only to the staged allocator.
allocator = work / "dlmalloc-rs"
shutil.copytree(src / "dlmalloc-rs/src", allocator / "src")
shutil.copy(src / "dlmalloc-rs/Cargo.toml", allocator)
edit(allocator / "src/dlmalloc.rs", "usize::max_value()", "usize::MAX")
manifest = manifest.replace('path = "dlmalloc-rs"', f'path = "{allocator}"')
manifest = manifest.replace('target_os = "redox"', 'all()').replace('[build-dependencies]\ncc = "1"', '')
manifest = manifest.split("[patch.crates-io]")[0]
manifest = manifest.replace('[dependencies]', f'[dependencies]\nkmiri-user = {{ path = "{programs}/kmiri-user" }}')
(dst / "Cargo.toml").write_text(manifest)
client = work / "client"
client.mkdir()
live = sys.argv[2] == "true"
manifest_path = programs / "redox" / ("live" if live else "") / "Cargo.toml"
text = manifest_path.read_text()
text = re.sub(r'path = "([^"]+)"', lambda m: f'path = "{(manifest_path.parent / m[1]).resolve()}"', text)
text = text.replace('[dependencies]', f'[dependencies]\nrelibc = {{ path = "{dst}", default-features = false, features = ["no_trace"] }}')
text += '\n[features]\noriginal = []\n' if not live else ''
if live:
    text = text.replace('live = []', 'live = []\noriginal = []')
(client / "Cargo.toml").write_text(text)
manifest = work / "Cargo.toml"
s = manifest.read_text()
features = '"original", "live"' if live else '"original"'
s = re.sub(r'^redox-console = .*$', f'redox-console = {{ path = "{client}", features = [{features}] }}', s, flags=re.M)
manifest.write_text(s + f'\n[patch.crates-io]\nredox_syscall = {{ path = "{abi}" }}\n')
shutil.copy(src / "Cargo.lock", work / "Cargo.lock")

# Emit evidence inside the selected function bodies, not in the test client.
# Reject drift instead of silently recording a hit for a different function.
def instrument(path, label, names):
    text = path.read_text()
    for name in names:
        marker_text = f'[relibc] {label}::{name}\\n'
        if marker_text in text:
            continue
        pattern = rf"\bfn {name}\([^{{]+\{{"
        hits = list(re.finditer(pattern, text))
        if len(hits) != 1:
            raise ValueError(f"{path}: expected one {name} definition")
        at = hits[0].end()
        marker = f'\n    crate::kmiri::trace(b"{marker_text}");'
        text = text[:at] + marker + text[at:]
    path.write_text(text)


header_instruments: dict[str, set[str]] = {
    "unistd": {"fork", "pipe", "read", "write", "close", "fsync", "ftruncate", "truncate", "dup", "dup2"},
    "fcntl": {"creat", "open"},
    "sys_time": {"gettimeofday"},
    "sys_mman": {"mmap", "munmap", "madvise"},
    "time": {"clock_gettime"},
    "stdio": {"printf", "puts"},
}
redox_instruments: set[str] = {
    "fork", "pipe2", "read", "write", "close", "openat", "fsync", "ftruncate",
    "fcntl", "dup2", "gettimeofday", "clock_gettime", "mmap", "munmap", "madvise",
}
manifest_toml = kernel / "redox-os/tests/manifest.toml"
if manifest_toml.is_file():
    manifest_data = tomllib.loads(manifest_toml.read_text())
    for case in manifest_data.get("cases", []):
        if not case.get("runner_enabled") or case.get("actual_path") != "relibc":
            continue
        oracle = case.get("oracle", {})
        for entry in (*oracle.get("required_entries", ()), *oracle.get("forbidden_entries", ())):
            if "::" not in entry:
                continue
            mod, fn_name = entry.split("::", 1)
            if mod == "redox":
                redox_instruments.add(fn_name)
            else:
                header_instruments.setdefault(mod, set()).add(fn_name)

for module, names in sorted(header_instruments.items()):
    instrument(dst / "src/header" / module / "mod.rs", module, sorted(names))
instrument(dst / "src/platform/redox/mod.rs", "redox", sorted(redox_instruments))

# Relocate the native FILE objects into the owning process for the lifetime
# of the translation. Retain the real line writer, lock and formatter.
stdio = dst / "src/header/stdio/default.rs"
edit(stdio,
     "pub static mut stdout: *mut FILE = default_stdout().get();\n"
     "#[allow(non_snake_case)]\n"
     "pub static mut stderr: *mut FILE = default_stderr().get();",
     """#[thread_local]
pub static mut stdout: *mut FILE = core::ptr::null_mut();
#[thread_local]
pub static mut stderr: *mut FILE = core::ptr::null_mut();

pub(crate) fn kmiri_stdout(f: impl FnOnce()) {
    let stream = GlobalFile::new(1, constants::F_NORD);
    let err_stream = alloc::boxed::Box::new(GlobalFile::new(2, constants::F_NORD));
    unsafe {
        (*stream.get()).file.reference = true;
        (*err_stream.get()).file.reference = true;
        stdout = stream.get();
        stderr = err_stream.get();
    }
    f();
    unsafe {
        stdout = core::ptr::null_mut();
        stderr = core::ptr::null_mut();
    }
}""")
edit(dst / "src/header/string/mod.rs",
     "    static STRERROR_BUF:",
     "    #[thread_local]\n    static STRERROR_BUF:")

# This bootstrap has no userspace namespace daemon. Resolve the one inherited
# pipe capability explicitly, while keeping the native POSIX slot allocator.
syscalls = dst / "redox-rt/src/sys.rs"
edit(syscalls, "pub fn open<T: AsRef<str>>(path: T, flags: usize) -> Result<usize> {",
     """pub fn open<T: AsRef<str>>(path: T, flags: usize) -> Result<usize> {
    if path.as_ref() == "/scheme/pipe" {
        let root = syscall::UPPER_FDTBL_TAG | syscall::GlobalSchemes::Pipe as usize;
        return openat_into_posix(root, "", flags, flags & syscall::O_FCNTL_MASK);
    }""")
text = syscalls.read_text()
begin = text.index("    let res = unsafe {", text.index("pub fn dup(fd:"))
end = text.index("    if res.is_err()", begin)
assert "syscall::SYS_DUP_INTO" in text[begin:end]
syscalls.write_text(text[:begin] + "    let res = syscall::dup_into(fd, out, buf);\n" + text[end:])
edit(calls, "unsafe { syscall4(SYS_DUP_INTO, fd, buf.as_ptr() as usize, buf.len(), out) }",
     "crate::kmiri::dup(fd, out, buf)")

# x86 memrchr caches a process-global function pointer. The staged library
# shares the kernel's image, so select memchr's portable backend directly.
edit(dst / "src/io/buffered.rs", r"memchr::memrchr(b'\n', buf)",
     r"memchr::arch::all::memchr::One::new(b'\n').rfind(buf)")

# Only the thread translation needs native pthread state and startup.
if threaded:
    from threads import prepare_threads
    prepare_threads(dst, abi, edit, instrument)
else:
    edit(syscalls, """pub fn posix_exit(status: i32) -> ! {
    loop {
        match this_proc_call(
            CallFlags::empty(),
            &[ProcCall::Exit as u64, (status & 0xFF) as u64],
        ) {
            Ok(_) => break,
            // procmgr can sometimes send EAGAIN.
            // cannot disable signals so kernel might send EINTR.
            Err(Error { errno: EINTR } | Error { errno: EAGAIN }) => continue,
            Err(e) => panic!("failed to call proc mgr with Exit: {e}"),
        }
    }
    let _ = syscall::write(1, b"redox-rt: ProcCall::Exit FAILED, abort()ing!\\n");
    panic!("relibc abort");
}""", """pub fn posix_exit(status: i32) -> ! {
    let _ = (EINTR, EAGAIN);
    panic!("relibc _exit({status})");
}""")
