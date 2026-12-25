use super::*;
use std::{
    ffi::CString,
    fs::{File, OpenOptions},
    io::Write,
    os::unix::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawFd,
    },
    sync::atomic::{AtomicU64, Ordering},
};

#[link(name = "sandbox")]
unsafe extern "C" {
    fn CC_SHA256(data: *const u8, len: u32, output: *mut u8) -> *mut u8;
    fn sandbox_init(profile: *const libc::c_char, flags: u64, error: *mut *mut libc::c_char)
    -> i32;
    fn sandbox_free_error(error: *mut libc::c_char);
}
pub fn text(p: &Path) -> &str {
    p.to_str().expect("A build path must be valid UTF-8")
}
pub fn child(p: &Path) -> Result<&str> {
    p.file_name()
        .and_then(|v| v.to_str())
        .ok_or_else(|| "Missing or invalid file name".into())
}
pub fn inside(root: &Path, relative: impl AsRef<Path>) -> Result<PathBuf> {
    let mut p = PathBuf::new();
    for part in root.join(relative).components() {
        use std::path::Component::*;
        match part {
            RootDir | Normal(_) => p.push(part.as_os_str()),
            CurDir => (),
            ParentDir => {
                require!(p.pop(), "Invalid path")
            }
            Prefix(_) => fail!("Unsupported path"),
        }
    }
    require!(
        p.starts_with(root),
        "Path escapes its input directory: {}",
        p.display()
    );
    let mut cursor = p.as_path();
    while !cursor.try_exists()? {
        require!(!cursor.is_symlink(), "Broken link: {}", cursor.display());
        cursor = cursor.parent().ok_or("Missing path")?;
    }
    require!(
        cursor.canonicalize()? == cursor,
        "Path through a link: {}",
        p.display()
    );
    Ok(p)
}
pub fn listing(folder: &Path) -> Result<Vec<PathBuf>> {
    let mut paths = fs::read_dir(folder)
        .map_err(|e| format!("Read {}: {e}", folder.display()))?
        .map(|v| v.map(|f| f.path()))
        .collect::<io::Result<Vec<_>>>()?;
    paths.sort_unstable();
    Ok(paths)
}
pub fn hex(d: &[u8; 32]) -> String {
    const HEX: &[u8] = b"0123456789abcdef";
    let mut v = Vec::with_capacity(64);
    for &b in d {
        v.push(HEX[(b >> 4) as usize]);
        v.push(HEX[(b & 15) as usize]);
    }
    String::from_utf8(v).unwrap()
}
pub fn digest(input: &[u8]) -> String {
    let mut output = [0; 32];
    let len = u32::try_from(input.len()).expect("Input exceeds digest size limit");
    // Both buffers are valid for the length of this synchronous operation.
    unsafe {
        CC_SHA256(input.as_ptr(), len, output.as_mut_ptr());
    }
    hex(&output)
}
pub fn hash(v: impl Serialize) -> Result<String> {
    Ok(digest(&serde_json::to_vec(&v)?))
}
pub fn read<T: DeserializeOwned>(path: &Path) -> Result<T> {
    let bytes = contents(path)?;
    serde_json::from_slice(&bytes).map_err(|e| format!("Parse {}: {e}", path.display()).into())
}
pub fn contents(path: &Path) -> Result<Vec<u8>> {
    use std::io::Read;
    let mut f = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|e| format!("Read {}: {e}", path.display()))?;
    let meta = f.metadata()?;
    require!(
        meta.is_file() && meta.len() <= u32::MAX as u64,
        "Unsupported file {}",
        path.display()
    );
    let mut data = Vec::with_capacity(meta.len() as usize);
    f.read_to_end(&mut data)?;
    require!(
        data.len() as u64 == meta.len(),
        "File size changed during read: {}",
        path.display()
    );
    Ok(data)
}
static SERIAL: AtomicU64 = AtomicU64::new(0);
pub fn unique(parent: &Path, tag: &str) -> PathBuf {
    parent.join(format!(
        ".{tag}-{}-{}",
        std::process::id(),
        SERIAL.fetch_add(1, Ordering::Relaxed)
    ))
}
pub fn write(path: &Path, bytes: impl AsRef<[u8]>) -> Result<()> {
    let parent = path.parent().ok_or("Invalid output path")?;
    fs::create_dir_all(parent)?;
    let tmp = unique(parent, "save");
    let mut file = File::create_new(&tmp)?;
    if let Err(err) = file
        .write_all(bytes.as_ref())
        .and_then(|_| fs::rename(&tmp, path))
    {
        let _ = fs::remove_file(&tmp);
        return Err(err.into());
    }
    Ok(())
}
pub fn save(path: &Path, val: impl Serialize) -> Result<()> {
    write(path, serde_json::to_vec(&val)?)
}
pub fn plist(path: &Path) -> Result<Value> {
    let result = Command::new("/usr/bin/plutil")
        .args(["-convert", "json", "-o", "-"])
        .arg(path)
        .output()?;
    require!(
        result.status.success(),
        "Cannot read property list {}",
        path.display()
    );
    Ok(serde_json::from_slice(&result.stdout)?)
}
pub fn clone_tree(from: &Path, to: &Path) -> Result<()> {
    let src = CString::new(from.as_os_str().as_bytes())?;
    let dst = CString::new(to.as_os_str().as_bytes())?;
    if unsafe {
        libc::clonefile(src.as_ptr(), dst.as_ptr(), 0x0001 /* CLONE_NOFOLLOW */)
    } != 0
    {
        let err = io::Error::last_os_error();
        if !matches!(err.raw_os_error(), Some(libc::EXDEV) | Some(libc::ENOTSUP)) {
            fail!("Clone {} to {}: {err}", from.display(), to.display())
        }
        require!(
            !from.is_symlink() && !to.try_exists()? && !to.is_symlink(),
            "Unexpected clone path"
        );
        if from.is_dir() {
            fs::create_dir(to)?;
            for item in listing(from)? {
                clone_tree(&item, &to.join(child(&item)?))?
            }
        } else {
            fs::copy(from, to)?;
        }
    }
    Ok(())
}
pub fn private(path: &Path) -> Result<()> {
    let m = path.symlink_metadata()?;
    require!(
        m.is_dir() && m.uid() == unsafe { libc::getuid() } && m.mode() & 0o022 == 0,
        "Use a private build directory: {}",
        path.display()
    );
    Ok(())
}
pub fn lock(dir: &Path, shared: bool) -> Result<File> {
    private(dir)?;
    let f = OpenOptions::new()
        .read(true)
        .write(!shared)
        .create(!shared)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(dir.join("build.lock"))?;
    let m = f.metadata()?;
    require!(
        m.is_file()
            && m.uid() == unsafe { libc::getuid() }
            && m.nlink() == 1
            && m.mode() & 0o022 == 0,
        "Invalid build lock"
    );
    let kind = if shared {
        libc::LOCK_SH | libc::LOCK_NB
    } else {
        libc::LOCK_EX
    };
    if unsafe { libc::flock(f.as_raw_fd(), kind) } != 0 {
        fail!("Build directory in use: {}", dir.display())
    }
    Ok(f)
}
pub fn confine(path: &Path) -> Result<()> {
    let dir = text(path);
    require!(
        !dir.contains(['"', '\\', '\n', '\r']),
        "Unsupported temporary directory"
    );
    let temp = Command::new("/usr/bin/getconf")
        .arg("DARWIN_USER_TEMP_DIR")
        .output()?;
    require!(temp.status.success(), "Cannot find the temporary directory");
    let home = Path::new(std::str::from_utf8(&temp.stdout)?.trim()).canonicalize()?;
    require!(
        home.starts_with("/private/var/folders") && child(&home)? == "T",
        "Unexpected temporary directory"
    );
    let profile = CString::new(format!(
        r##"(version 1)(allow default)
        (deny process-exec (regex #"/(xcodebuild|XCBBuildService|SWBBuildService)$"))
        (deny process-exec (literal "/usr/bin/false"))
        (deny network-outbound)(deny file-write*)
        (allow file-write* (subpath "{dir}") (literal "/dev/null")
         (regex #"^{}/([.]?AppIcon[0-9]+[^/]+[.]png|actool-|[A-F0-9]+-|ibtoold-[0-9]+|Untitled-[a-zA-Z0-9]+[.]uicatalog|TemporaryItems/|[.]TemporaryItems/)"))"##,
        text(&home)
    ))?;
    let mut reason = std::ptr::null_mut();
    // Enter before spawning threads or loading the project. Children inherit the same profile.
    if unsafe { sandbox_init(profile.as_ptr(), 0, &mut reason) } != 0 {
        if !reason.is_null() {
            unsafe { sandbox_free_error(reason) }
        }
        fail!("Unable to enter build sandbox");
    }
    require!(
        matches!(Command::new("/usr/bin/false").status(),Err(e) if e.kind()==io::ErrorKind::PermissionDenied)
            && Command::new("/usr/bin/true").status()?.success(),
        "Build confinement is inactive"
    );
    Ok(())
}
