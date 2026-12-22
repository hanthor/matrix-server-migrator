//! Local dashboard over shared plan loading, execution, and read-back gates.
//!
//! The server starts a program, so its trust boundary is narrow:
//! - what runs, and on which files and database, comes only from the server's
//!   own configuration (`MIGRATOR_*`); a request picks a mode and nothing else;
//! - it listens on loopback only;
//! - every `/api` route needs the bearer token printed at startup, because any
//!   local user can reach a loopback port;
//! - every route checks `Host` (DNS rebinding) and `Origin` (other sites).
use anyhow::Context;
use axum::{
    extract::{Request, State},
    http::{header, HeaderMap, StatusCode},
    middleware::{self, Next},
    response::{Html, IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use migrator_core::{Execution, Plan, RunOptions, SourceConfig};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
};
use tokio::sync::Mutex;

/// Loopback only. There is deliberately no setting for this.
const LISTEN: std::net::SocketAddr =
    std::net::SocketAddr::new(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST), 8471);
/// Names a browser may use for the listener. Anything else is DNS rebinding.
const ALLOWED_HOSTS: [&str; 2] = ["127.0.0.1:8471", "localhost:8471"];
const MIN_TOKEN_LEN: usize = 32;

#[derive(Clone)]
struct AppState {
    token: Arc<str>,
    runs: Arc<Mutex<HashMap<u64, RunRecord>>>,
    next_id: Arc<AtomicU64>,
}

#[derive(Clone)]
struct RunRecord {
    status: String,
    execution: Option<Execution>,
    gate_error: Option<String>,
}

async fn dashboard() -> Html<String> {
    // Static: the page is served without a token, so it carries no plan data.
    Html(r#"<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Matrix migrator</title>
<style>body{font-family:system-ui,sans-serif;max-width:64rem;margin:3rem auto;padding:0 1rem;color:#202c35;background:#f7f8fa}h1{font-size:2rem}section{padding:1.5rem;background:white;border:1px solid #d5dde3;border-radius:8px;margin:1rem 0}button{background:#215b82;color:white;border:0;border-radius:5px;padding:.7rem 1rem;margin:.3rem;cursor:pointer}button:disabled{opacity:.5}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#eef2f5;padding:1rem;border-radius:5px}a{color:#215b82}p{line-height:1.5}</style></head><body>
<h1>Matrix homeserver migrator</h1><p id="plan-name">Loading plan.</p>
<section><h2>Source inventory</h2><p>Preview the retained rooms, local users, and every scope exclusion.</p>
<button id="inventory">Read inventory</button><button id="plan">View plan</button><pre id="inventory-result">Inventory has not been read.</pre></section>
<section><h2>Rehearsal and validation</h2><p>A dry run replays source history. Validation checks an existing imported store. Real imports run through the operator CLI.</p>
<button id="dry">Start dry run</button><button id="validate">Validate imported store</button><pre id="run-result">No run started.</pre></section>
<section><h2>Saved checkpoint</h2><p>Inspect the last saved read-back evidence. A passing report still needs a tested backup, client witness, and federation drill before cutover.</p>
<button id="report">Inspect checkpoint</button><pre id="report-result">No checkpoint inspected.</pre></section>
<script>
const show=(id,value)=>document.getElementById(id).textContent=JSON.stringify(value,null,2);
const fragment=new URLSearchParams(location.hash.slice(1)).get('token');
if(fragment){sessionStorage.setItem('migrator-token',fragment);history.replaceState(null,'',location.pathname)}
const token=sessionStorage.getItem('migrator-token')||'';
async function request(path,options={}){const response=await fetch(path,{...options,headers:{...options.headers,Authorization:'Bearer '+token}});return await response.json()}
request('/api/plan').then(p=>{document.getElementById('plan-name').textContent=p.name||p.error}).catch(e=>{document.getElementById('plan-name').textContent=String(e)});
document.getElementById('plan').onclick=async()=>{try{show('inventory-result',await request('/api/plan'))}catch(e){show('inventory-result',{error:String(e)})}};
document.getElementById('inventory').onclick=async()=>{try{show('inventory-result',await request('/api/inventory'))}catch(e){show('inventory-result',{error:String(e)})}};
document.getElementById('report').onclick=async()=>{try{show('report-result',await request('/api/report'))}catch(e){show('report-result',{error:String(e)})}};
async function run(validate){const buttons=[document.getElementById('dry'),document.getElementById('validate')];buttons.forEach(b=>b.disabled=true);try{let result=await request('/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dry_run:!validate,validate_only:validate})});show('run-result',result);while(result.run_id&&result.status==='running'){await new Promise(r=>setTimeout(r,3000));result=await request('/api/run/'+result.run_id);show('run-result',result)}}catch(e){show('run-result',{error:String(e)})}finally{buttons.forEach(b=>b.disabled=false)}}
document.getElementById('dry').onclick=()=>run(false);document.getElementById('validate').onclick=()=>run(true);
</script></body></html>"#.to_owned())
}

async fn plan() -> Json<Value> {
    Json(match Plan::from_env() {
        Ok(plan) => serde_json::to_value(plan.redacted()).unwrap_or_default(),
        Err(error) => json!({"error": format!("{error:#}")}),
    })
}

async fn inventory() -> Json<Value> {
    let result = match Plan::from_env() {
        Ok(plan) => plan.inventory().await,
        Err(error) => Err(error),
    };
    Json(match result {
        Ok(inventory) => serde_json::to_value(inventory).unwrap_or_default(),
        Err(error) => json!({"error": format!("{error:#}")}),
    })
}

async fn report() -> Json<Value> {
    let result = (|| -> anyhow::Result<Value> {
        let checkpoint = PathBuf::from(std::env::var("MIGRATOR_CHECKPOINT")?);
        let expected = std::env::var("MIGRATOR_EXPECTED_ROOMS")?.parse::<usize>()?;
        let execution = migrator_core::read_execution(&checkpoint, 0)?;
        let plan = Plan::from_env()?;
        let gates = migrator_core::check_execution_mode(&execution, &plan)
            .and_then(|()| migrator_core::check_gates(&execution, expected));
        Ok(
            json!({"execution": execution, "saved_report_gates_passed": gates.is_ok(),
            "gate_error": gates.err().map(|error| error.to_string()),
            "note": "saved evidence; use Validate imported store for a fresh read-back"}),
        )
    })();
    Json(result.unwrap_or_else(|error| json!({"error": format!("set MIGRATOR_CHECKPOINT and MIGRATOR_EXPECTED_ROOMS: {error}")})))
}

/// The caller picks a mode. The plan, executable, config, checkpoint, and
/// database are server configuration, and naming one here is an error rather
/// than something to ignore quietly.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct RunRequest {
    #[serde(default)]
    dry_run: bool,
    #[serde(default)]
    validate_only: bool,
    #[serde(default)]
    no_validate: bool,
}

/// What a run uses, all of it from the server's environment.
struct RunConfig {
    plan: Plan,
    config: PathBuf,
    checkpoint: PathBuf,
}

impl RunConfig {
    fn from_env() -> anyhow::Result<Self> {
        let path = |name: &str| {
            std::env::var_os(name)
                .map(PathBuf::from)
                .with_context(|| format!("set {name}"))
        };
        Ok(Self {
            plan: Plan::from_env()?,
            config: path("MIGRATOR_CONFIG")?,
            checkpoint: path("MIGRATOR_CHECKPOINT")?,
        })
    }
}

fn error(status: StatusCode, message: impl ToString) -> (StatusCode, Json<Value>) {
    (status, Json(json!({"error": message.to_string()})))
}

/// A header's value, when it is present exactly once and is plain text.
fn single(headers: &HeaderMap, name: header::HeaderName) -> Option<&str> {
    let mut values = headers.get_all(name).iter();
    let value = values.next()?.to_str().ok()?;
    values.next().is_none().then_some(value)
}

/// Compare without an early exit, so timing does not reveal a prefix.
fn token_matches(given: &str, expected: &str) -> bool {
    given.len() == expected.len()
        && given
            .bytes()
            .zip(expected.bytes())
            .fold(0, |difference, (a, b)| difference | (a ^ b))
            == 0
}

/// Runs in front of every route, unknown paths included.
async fn guard(State(state): State<AppState>, request: Request, next: Next) -> Response {
    let headers = request.headers();
    if !single(headers, header::HOST).is_some_and(|host| ALLOWED_HOSTS.contains(&host)) {
        return error(StatusCode::FORBIDDEN, "unexpected Host header").into_response();
    }
    if headers.contains_key(header::ORIGIN)
        && !single(headers, header::ORIGIN)
            .and_then(|origin| origin.strip_prefix("http://"))
            .is_some_and(|host| ALLOWED_HOSTS.contains(&host))
    {
        return error(StatusCode::FORBIDDEN, "cross-origin request refused").into_response();
    }
    // Only the static page is open; it holds no data and cannot start a run.
    if request.uri().path() != "/"
        && !single(headers, header::AUTHORIZATION)
            .and_then(|value| value.strip_prefix("Bearer "))
            .is_some_and(|given| token_matches(given, &state.token))
    {
        return error(
            StatusCode::UNAUTHORIZED,
            "missing or wrong token; open the URL printed when migrator-web started",
        )
        .into_response();
    }
    let mut response = next.run(request).await;
    for (name, value) in [
        (header::CACHE_CONTROL, "no-store"),
        (header::REFERRER_POLICY, "no-referrer"),
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        (
            header::CONTENT_SECURITY_POLICY,
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; \
             connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        ),
    ] {
        response
            .headers_mut()
            .insert(name, header::HeaderValue::from_static(value));
    }
    response
}

/// `MIGRATOR_WEB_TOKEN`, or a fresh random token for this process.
fn web_token(configured: Option<String>) -> anyhow::Result<String> {
    if let Some(token) = configured {
        anyhow::ensure!(
            token.len() >= MIN_TOKEN_LEN && token.bytes().all(|b| b.is_ascii_alphanumeric()),
            "MIGRATOR_WEB_TOKEN must be at least {MIN_TOKEN_LEN} letters and digits"
        );
        return Ok(token);
    }
    let mut bytes = [0u8; 32];
    std::io::Read::read_exact(&mut std::fs::File::open("/dev/urandom")?, &mut bytes)
        .context("reading a random token")?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

async fn run_start(
    State(state): State<AppState>,
    Json(request): Json<RunRequest>,
) -> (StatusCode, Json<Value>) {
    if !request.dry_run && !request.validate_only {
        return error(
            StatusCode::BAD_REQUEST,
            "use the CLI for real imports; the API starts dry runs or validation",
        );
    }
    if request.validate_only && (request.dry_run || request.no_validate) {
        return error(
            StatusCode::BAD_REQUEST,
            "validate-only cannot be combined with dry-run or no-validate",
        );
    }
    let RunConfig {
        plan,
        config,
        checkpoint,
    } = match RunConfig::from_env() {
        Ok(config) => config,
        Err(err) => return error(StatusCode::BAD_REQUEST, format!("{err:#}")),
    };
    start(state, plan, config, checkpoint, request).await
}

async fn start(
    state: AppState,
    plan: Plan,
    config: PathBuf,
    checkpoint: PathBuf,
    request: RunRequest,
) -> (StatusCode, Json<Value>) {
    let SourceConfig::SynapsePostgres { conn, .. } = &plan.source;
    let conn = conn.clone();
    let options = RunOptions {
        dry_run: request.dry_run,
        validate_only: request.validate_only,
        no_validate: request.no_validate,
    };
    if let Err(err) = migrator_core::argv(&plan, &config, &conn, &checkpoint, &options) {
        return error(StatusCode::BAD_REQUEST, err);
    }
    let mut records = state.runs.lock().await;
    if records.values().any(|record| record.status == "running") {
        return error(StatusCode::CONFLICT, "an operation is already running");
    }
    let id = state.next_id.fetch_add(1, Ordering::SeqCst);
    records.insert(
        id,
        RunRecord {
            status: "running".to_owned(),
            execution: None,
            gate_error: None,
        },
    );
    drop(records);
    let runs = state.runs.clone();
    tokio::spawn(async move {
        let result = async {
            let expected = if options.validate_only {
                Some(plan.inventory().await?)
            } else {
                None
            };
            let execution =
                migrator_core::execute(&plan, &config, &conn, &checkpoint, &options).await?;
            let current = if options.validate_only {
                Some(plan.inventory().await?)
            } else {
                None
            };
            let gate_error = expected.into_iter().chain(current).find_map(|inventory| {
                migrator_core::check_plan_gates(&execution, &plan, &inventory)
                    .err()
                    .map(|error| error.to_string())
            });
            Ok::<_, anyhow::Error>((execution, gate_error))
        }
        .await;
        let record = match result {
            Ok((execution, gate_error)) => RunRecord {
                status: if execution.returncode == 0 && gate_error.is_none() {
                    "complete"
                } else {
                    "failed"
                }
                .to_owned(),
                execution: Some(execution),
                gate_error,
            },
            Err(err) => RunRecord {
                status: "failed".to_owned(),
                execution: None,
                gate_error: Some(err.to_string()),
            },
        };
        runs.lock().await.insert(id, record);
    });
    (
        StatusCode::ACCEPTED,
        Json(json!({"run_id": id, "status": "running"})),
    )
}

async fn run_status(
    State(state): State<AppState>,
    axum::extract::Path(id): axum::extract::Path<u64>,
) -> (StatusCode, Json<Value>) {
    let guard = state.runs.lock().await;
    match guard.get(&id) {
        Some(record) => (
            StatusCode::OK,
            Json(json!({"run_id": id, "status": record.status,
            "execution": record.execution, "gate_error": record.gate_error})),
        ),
        None => error(
            StatusCode::NOT_FOUND,
            "unknown run id; saved checkpoint evidence is at /api/report",
        ),
    }
}

fn app(state: AppState) -> Router {
    Router::new()
        .route("/", get(dashboard))
        .route("/api/plan", get(plan))
        .route("/api/inventory", get(inventory))
        .route("/api/inventory/run", post(inventory))
        .route("/api/report", get(report))
        .route("/api/run", post(run_start))
        .route("/api/run/{id}", get(run_status))
        .layer(middleware::from_fn_with_state(state.clone(), guard))
        .with_state(state)
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    Plan::from_env()?;
    let token = web_token(std::env::var("MIGRATOR_WEB_TOKEN").ok())?;
    let state = AppState {
        token: token.as_str().into(),
        runs: Arc::new(Mutex::new(HashMap::new())),
        next_id: Arc::new(AtomicU64::new(1)),
    };
    let listener = tokio::net::TcpListener::bind(LISTEN).await?;
    // The fragment never leaves the browser, so the token stays out of requests' URLs.
    println!("migrator-web on http://{LISTEN}/#token={token}");
    axum::serve(listener, app(state)).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::{to_bytes, Body};
    use tower::ServiceExt;

    const TOKEN: &str = "0123456789abcdef0123456789abcdef";

    fn state() -> AppState {
        AppState {
            token: TOKEN.into(),
            runs: Arc::new(Mutex::new(HashMap::new())),
            next_id: Arc::new(AtomicU64::new(1)),
        }
    }

    fn dry_run() -> RunRequest {
        RunRequest {
            dry_run: true,
            validate_only: false,
            no_validate: false,
        }
    }

    fn plan_running(binary: &str) -> Plan {
        let mut plan = migrator_core::reilly_prototype();
        let migrator_core::TargetConfig::SpindleImport { binary: target, .. } = &mut plan.target;
        *target = binary.to_owned();
        plan
    }

    /// A request as the dashboard sends it; tests change one thing at a time.
    fn api(method: &str, path: &str) -> axum::http::request::Builder {
        Request::builder()
            .method(method)
            .uri(path)
            .header("content-type", "application/json")
            .header("host", "127.0.0.1:8471")
            .header("authorization", format!("Bearer {TOKEN}"))
    }

    async fn send(state: &AppState, request: Request) -> (StatusCode, String) {
        let response = app(state.clone()).oneshot(request).await.unwrap();
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, String::from_utf8(body.to_vec()).unwrap())
    }

    /// Regression for #36.
    #[tokio::test]
    async fn request_body_cannot_name_what_runs() {
        let dir = std::env::temp_dir().join(format!("migrator-web-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let checkpoint = dir.join("report.json");
        let plan = serde_json::to_value(plan_running("/bin/true")).unwrap();
        for (field, value) in [
            ("plan", plan),
            ("binary", json!("/bin/true")),
            ("target", json!({"binary": "/bin/true"})),
            ("spindle_config", json!("/tmp/evil.toml")),
            ("checkpoint", json!(checkpoint)),
            ("pg_conn", json!("host=attacker.example")),
        ] {
            let state = state();
            let mut body = json!({"dry_run": true});
            body[field] = value;
            let request = api("POST", "/api/run")
                .body(Body::from(body.to_string()))
                .unwrap();
            let (status, text) = send(&state, request).await;
            assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{field}: {text}");
            assert!(text.contains("unknown field"), "{field}: {text}");
            assert!(state.runs.lock().await.is_empty(), "{field} started a run");
        }
        assert!(!checkpoint.with_extension("run.log").exists());
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[tokio::test]
    async fn every_api_route_needs_the_token() {
        for (method, path) in [
            ("GET", "/api/plan"),
            ("GET", "/api/inventory"),
            ("POST", "/api/inventory/run"),
            ("GET", "/api/report"),
            ("POST", "/api/run"),
            ("GET", "/api/run/1"),
        ] {
            for value in ["", "Bearer ", "Bearer wrong", TOKEN] {
                let mut request = api(method, path).body(Body::from("{}")).unwrap();
                request.headers_mut().remove(header::AUTHORIZATION);
                if !value.is_empty() {
                    let value = header::HeaderValue::from_static(value);
                    request.headers_mut().insert(header::AUTHORIZATION, value);
                }
                let (status, _) = send(&state(), request).await;
                assert_eq!(
                    status,
                    StatusCode::UNAUTHORIZED,
                    "{method} {path} {value:?}"
                );
            }
        }
        let request = api("GET", "/api/run/1").body(Body::empty()).unwrap();
        assert_eq!(send(&state(), request).await.0, StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn refuses_rebound_hosts_and_other_origins() {
        for host in [
            "evil.example:8471",
            "127.0.0.1",
            "127.0.0.1:8471.evil.example",
        ] {
            for path in ["/", "/api/run/1"] {
                let mut request = api("GET", path).body(Body::empty()).unwrap();
                let value = header::HeaderValue::from_static(host);
                request.headers_mut().insert(header::HOST, value);
                let (status, _) = send(&state(), request).await;
                assert_eq!(status, StatusCode::FORBIDDEN, "{host} {path}");
            }
        }
        for (origin, expected) in [
            ("http://evil.example", StatusCode::FORBIDDEN),
            ("null", StatusCode::FORBIDDEN),
            ("http://127.0.0.1:9999", StatusCode::FORBIDDEN),
            ("http://127.0.0.1:8471", StatusCode::NOT_FOUND),
            ("http://localhost:8471", StatusCode::NOT_FOUND),
        ] {
            let request = api("GET", "/api/run/1")
                .header("origin", origin)
                .body(Body::empty())
                .unwrap();
            assert_eq!(send(&state(), request).await.0, expected, "{origin}");
        }
    }

    #[tokio::test]
    async fn open_page_has_no_token_and_allows_no_cross_origin_access() {
        let mut request = api("GET", "/").body(Body::empty()).unwrap();
        request.headers_mut().remove(header::AUTHORIZATION);
        let response = app(state()).oneshot(request).await.unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        assert!(!response
            .headers()
            .contains_key(header::ACCESS_CONTROL_ALLOW_ORIGIN));
        let policy = response.headers()[header::CONTENT_SECURITY_POLICY]
            .to_str()
            .unwrap();
        assert!(policy.contains("frame-ancestors 'none'"));
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert!(!String::from_utf8(body.to_vec()).unwrap().contains(TOKEN));
    }

    #[test]
    fn listens_on_loopback_and_rejects_weak_tokens() {
        assert!(LISTEN.ip().is_loopback());
        assert_eq!(web_token(Some(TOKEN.to_owned())).unwrap(), TOKEN);
        for weak in ["", "short", "0123456789abcdef0123456789abcde&"] {
            assert!(web_token(Some(weak.to_owned())).is_err());
        }
        let (first, second) = (web_token(None).unwrap(), web_token(None).unwrap());
        assert!(first.len() >= MIN_TOKEN_LEN && first != second);
    }

    #[tokio::test]
    async fn rejects_concurrent_jobs_before_touching_the_store() {
        let state = state();
        state.runs.lock().await.insert(
            1,
            RunRecord {
                status: "running".to_owned(),
                execution: None,
                gate_error: None,
            },
        );
        let (code, _) = start(
            state,
            plan_running("/bin/true"),
            "/unused.toml".into(),
            "/unused.json".into(),
            dry_run(),
        )
        .await;
        assert_eq!(code, StatusCode::CONFLICT);
    }

    #[tokio::test]
    async fn rejects_writes_and_conflicting_validation_modes() {
        let mut invalid = dry_run();
        invalid.dry_run = false;
        let (code, _) = run_start(State(state()), Json(invalid)).await;
        assert_eq!(code, StatusCode::BAD_REQUEST);
        let mut invalid = dry_run();
        invalid.validate_only = true;
        let (code, _) = run_start(State(state()), Json(invalid)).await;
        assert_eq!(code, StatusCode::BAD_REQUEST);
    }
}
