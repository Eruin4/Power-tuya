use std::collections::HashMap;
use std::io::{self, Read};
use std::os::fd::{FromRawFd, RawFd};
use std::os::unix::net::UnixListener as StdUnixListener;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::process::{Child, ChildStdin, ChildStdout, Command};
use tokio::sync::Mutex;
use tokio::time::timeout;

const MAX_FRAME: usize = 4096;
const DEVICE_TIMEOUT: Duration = Duration::from_secs(40);

#[derive(Deserialize, Serialize)]
struct Request {
    target: String,
    action: Action,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum Action {
    Status,
    On,
    Off,
}

struct Worker {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
}

type WorkerSlot = Arc<Mutex<Option<Worker>>>;

struct Broker {
    python: PathBuf,
    script: PathBuf,
    config: PathBuf,
    targets: HashMap<String, (String, WorkerSlot)>,
}

async fn read_frame(input: &mut (impl AsyncBufRead + Unpin)) -> io::Result<Vec<u8>> {
    let mut frame = Vec::new();
    input.take((MAX_FRAME + 1) as u64).read_until(b'\n', &mut frame).await?;
    if frame.len() > MAX_FRAME || !frame.ends_with(b"\n") {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(frame)
}

fn reply_error(code: &str) -> Value {
    json!({"ok": false, "error": code})
}

impl Worker {
    fn start(broker: &Broker, group: &str) -> io::Result<Self> {
        let mut command = Command::new(&broker.python);
        command
            .args(["-B", "-u"])
            .arg(&broker.script)
            .arg("--config")
            .arg(&broker.config)
            .arg("--serve-group")
            .arg(group)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true);
        let parent = std::process::id() as libc::pid_t;
        // The child must stop if the broker exits while a device command is in progress.
        unsafe {
            command.pre_exec(move || {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0) == -1 {
                    return Err(io::Error::last_os_error());
                }
                if libc::getppid() != parent {
                    libc::_exit(1);
                }
                Ok(())
            });
        }
        let mut child = command.spawn()?;
        let input = child.stdin.take().expect("worker stdin was piped");
        let output = BufReader::new(child.stdout.take().expect("worker stdout was piped"));
        Ok(Self { child, input, output })
    }

    async fn request(&mut self, request: &Request) -> io::Result<Value> {
        let mut frame = serde_json::to_vec(request)?;
        frame.push(b'\n');
        self.input.write_all(&frame).await?;
        let frame = read_frame(&mut self.output).await?;
        let result: Value = serde_json::from_slice(&frame)?;
        if !result.get("ok").is_some_and(Value::is_boolean) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        Ok(result)
    }
}

impl Broker {
    async fn operate(&self, request: Request) -> Value {
        let Some((group, slot)) = self.targets.get(&request.target) else {
            return reply_error("backend-unavailable");
        };
        let Ok(mut slot) = slot.try_lock() else {
            return reply_error("device-busy");
        };

        if let Some(worker) = slot.as_mut() {
            match worker.child.try_wait() {
                Ok(None) => (),
                Ok(Some(_)) => *slot = None,
                Err(_) => {
                    if let Some(mut worker) = slot.take() {
                        let _ = worker.child.kill().await;
                    }
                    return reply_error("backend-unavailable");
                }
            }
        }
        if slot.is_none() {
            match Worker::start(self, group) {
                Ok(worker) => *slot = Some(worker),
                Err(_) => return reply_error("backend-unavailable"),
            }
        }

        let worker = slot.as_mut().expect("worker was started");
        let code = match timeout(DEVICE_TIMEOUT, worker.request(&request)).await {
            Ok(Ok(result)) => return result,
            Ok(Err(_)) => "backend-unavailable",
            Err(_) => "device-timeout",
        };
        if let Some(mut worker) = slot.take() {
            let _ = worker.child.kill().await;
        }
        reply_error(code)
    }
}

async fn serve(broker: Arc<Broker>, mut socket: UnixStream) -> io::Result<()> {
    let mut input = BufReader::new(&mut socket);
    let frame = timeout(Duration::from_secs(2), read_frame(&mut input)).await??;
    let request = serde_json::from_slice(&frame)?;
    let mut output = serde_json::to_vec(&broker.operate(request).await)?;
    output.push(b'\n');
    timeout(Duration::from_secs(2), socket.write_all(&output)).await??;
    Ok(())
}

fn inherited_listener(fd: RawFd) -> io::Result<UnixListener> {
    // The API transfers an open listener via pass_fds. Keep it out of the Python workers.
    if unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } == -1 {
        return Err(io::Error::last_os_error());
    }
    let listener = unsafe { StdUnixListener::from_raw_fd(fd) };
    listener.set_nonblocking(true)?;
    UnixListener::from_std(listener)
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args_os().skip(1);
    let fd = args.next().and_then(|arg| arg.into_string().ok()).ok_or("expected listener fd")?;
    let python = args.next().ok_or("expected Python executable")?.into();
    let script = args.next().ok_or("expected worker script")?.into();
    let config = args.next().ok_or("expected device configuration path")?.into();
    let mut groups: HashMap<String, WorkerSlot> = HashMap::new();
    let mut targets = HashMap::new();
    for entry in args {
        let entry = entry.to_str().ok_or("invalid device mapping")?;
        let (target, group) = entry.split_once('=').ok_or("invalid device mapping")?;
        let slot = groups.entry(group.to_owned()).or_default();
        targets.insert(target.to_owned(), (group.to_owned(), Arc::clone(slot)));
    }
    let broker = Arc::new(Broker { python, script, config, targets });
    let listener = inherited_listener(fd.parse()?)?;
    let api_pid = unsafe { libc::getppid() };

    // The API owns this pipe for the lifetime of the broker.
    std::thread::spawn(|| {
        let _ = io::stdin().read(&mut [0]);
        std::process::exit(0);
    });
    loop {
        let (socket, _) = listener.accept().await?;
        if socket.peer_cred().ok().and_then(|peer| peer.pid()) != Some(api_pid) {
            continue;
        }
        let broker = Arc::clone(&broker);
        tokio::spawn(async move {
            let _ = serve(broker, socket).await;
        });
    }
}
