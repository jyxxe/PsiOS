use psios_api::{ApiError, Client, VERSION, contract, parse, read_frame, write_frame};
use serde_json::{Value, json};
use std::{
    env, fs,
    io::{ErrorKind, Write},
    os::unix::net::{UnixListener, UnixStream},
    path::PathBuf,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const BUDGET: Duration = Duration::from_millis(400);
const STALL: Duration = Duration::from_secs(2);

struct SocketPath(PathBuf);

impl Drop for SocketPath {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

fn fixture() -> (SocketPath, UnixListener) {
    let path =
        SocketPath(env::temp_dir().join(format!("psios-wait-{}.sock", uuid::Uuid::new_v4())));
    let listener = UnixListener::bind(&path.0).unwrap();
    listener.set_nonblocking(true).unwrap();
    (path, listener)
}

fn request(listener: &UnixListener, method: &str) -> (UnixStream, Value) {
    let start = Instant::now();
    let mut socket = loop {
        match listener.accept() {
            Ok((socket, _)) => break socket,
            Err(err) if err.kind() == ErrorKind::WouldBlock && start.elapsed() < STALL => {
                thread::sleep(Duration::from_millis(2));
            }
            Err(err) => panic!("did not accept {method}: {err}"),
        }
    };
    socket.set_read_timeout(Some(STALL)).unwrap();
    let request = parse(&read_frame(&mut socket).unwrap()).unwrap();
    assert_eq!(request["method"], method);
    assert_eq!(request["params"]["id"], "test-task");
    (socket, request)
}

fn snapshot(request: &Value, lifecycle: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({
        "schema_version": VERSION,
        "request_id": request["request_id"],
        "result": {"lifecycle": lifecycle},
    }))
    .unwrap()
}

fn rejection(request: &Value, code: &str) -> Vec<u8> {
    let mut error = ApiError::new(code, "fixture rejection");
    error.request_id = request["request_id"].as_str().unwrap().to_owned();
    serde_json::to_vec(&json!({
        "schema_version": VERSION,
        "request_id": request["request_id"],
        "error": error,
    }))
    .unwrap()
}

fn assert_deadline(client: &Client) {
    let start = Instant::now();
    let error = client.wait("test-task", BUDGET).unwrap_err();
    assert_eq!(error.code, "DeadlineExceeded", "{error}");
    assert!(
        start.elapsed() < Duration::from_millis(1000),
        "the transport exceeded the wait budget: {:?}",
        start.elapsed()
    );
}

#[test]
fn task_wait_budget_bounds_a_stalled_response() {
    let (path, listener) = fixture();
    let (release, hold) = mpsc::channel();
    thread::scope(|scope| {
        scope.spawn(move || {
            let (_socket, _) = request(&listener, "Task.Wait");
            let _ = hold.recv_timeout(STALL);
        });
        assert_deadline(&Client::new(&path.0, "fixture-token"));
        release.send(()).unwrap();
    });
}

#[test]
fn task_wait_budget_is_not_renewed_by_response_fragments() {
    let (path, listener) = fixture();
    thread::scope(|scope| {
        scope.spawn(move || {
            let (mut socket, request) = request(&listener, "Task.Wait");
            let body = snapshot(&request, "Succeeded");
            let mut frame = (body.len() as u32).to_be_bytes().to_vec();
            frame.extend(body);
            for part in frame.chunks(5) {
                if socket.write_all(part).is_err() {
                    return;
                }
                thread::sleep(Duration::from_millis(70));
            }
        });
        assert_deadline(&Client::new(&path.0, "fixture-token"));
    });
}

#[test]
fn task_wait_fallback_spends_the_original_budget() {
    // Build the error schema outside the timed socket exchanges.
    contract(
        "error",
        &json!(ApiError::new("QueueFull", "fixture rejection")),
    )
    .unwrap();
    for code in ["QueueFull", "UnsupportedCapability"] {
        let (path, listener) = fixture();
        thread::scope(|scope| {
            scope.spawn(move || {
                let (mut wait_socket, wait_request) = request(&listener, "Task.Wait");
                thread::sleep(Duration::from_millis(240));
                write_frame(&mut wait_socket, &rejection(&wait_request, code)).unwrap();
                let (mut get_socket, get_request) = request(&listener, "Task.Get");
                thread::sleep(Duration::from_millis(240));
                let _ = write_frame(&mut get_socket, &snapshot(&get_request, "Succeeded"));
            });
            assert_deadline(&Client::new(&path.0, "fixture-token"));
        });
    }
}

#[cfg(target_os = "linux")]
#[test]
fn task_wait_budget_bounds_connection_when_listener_queue_is_full() {
    let (path, listener) = fixture();
    rustix::net::listen(&listener, 0).unwrap();
    let _queued = UnixStream::connect(&path.0).unwrap();
    let (release, hold) = mpsc::channel();
    thread::scope(|scope| {
        scope.spawn(move || {
            let _ = hold.recv_timeout(STALL);
            drop(listener);
        });
        assert_deadline(&Client::new(&path.0, "fixture-token"));
        release.send(()).unwrap();
    });
}

#[test]
fn task_wait_returns_ready_snapshots_and_preserves_zero_duration_polling() {
    for (budget, method, lifecycle) in [
        (BUDGET, "Task.Wait", "Succeeded"),
        (Duration::ZERO, "Task.Get", "Succeeded"),
        (Duration::ZERO, "Task.Get", "Running"),
    ] {
        let (path, listener) = fixture();
        thread::scope(|scope| {
            scope.spawn(move || {
                let (mut socket, request) = request(&listener, method);
                write_frame(&mut socket, &snapshot(&request, lifecycle)).unwrap();
            });
            let result = Client::new(&path.0, "fixture-token").wait("test-task", budget);
            if lifecycle == "Succeeded" {
                assert_eq!(result.unwrap(), json!({"lifecycle": lifecycle}));
            } else {
                assert_eq!(result.unwrap_err().code, "DeadlineExceeded");
            }
        });
    }
}

#[test]
fn task_wait_preserves_errors_that_arrive_before_the_deadline() {
    contract(
        "error",
        &json!(ApiError::new("PermissionDenied", "fixture rejection")),
    )
    .unwrap();
    let (path, listener) = fixture();
    let client = Client::new(&path.0, "fixture-token");
    thread::scope(|scope| {
        scope.spawn(move || {
            let (mut socket, request) = request(&listener, "Task.Wait");
            write_frame(&mut socket, &rejection(&request, "PermissionDenied")).unwrap();
        });
        assert_eq!(
            client.wait("test-task", BUDGET).unwrap_err().code,
            "PermissionDenied"
        );
    });
    assert_eq!(
        client.wait("test-task", BUDGET).unwrap_err().code,
        "DependencyUnavailable"
    );
}
