//! The local runtime coordinates model decisions with (and never independently executes) broker Tasks.
pub(crate) mod default_context;
pub(crate) mod fallback;
pub(crate) mod inference;
pub(crate) mod late_decision;
mod lease;
pub mod mail;
pub(crate) mod model_time;
pub(crate) mod pause;
pub(crate) mod provider_authority;
mod queue;
mod registry;
mod rejected_decision;
pub(crate) mod session_inputs;
pub(crate) mod tool_context;
pub(crate) mod usage;
pub(crate) mod work_admission_status;
#[cfg(test)]
mod work_admission_tests;
use crate::{
    broker,
    db::{Db, Doc},
    node::work_admission,
    policy,
    workflow::session_join,
    *,
};
pub(crate) use lease::{pending_for_grant, status as model_lease_status};
use psios_api::{ModelTokenUsage, canonical, id, sha256};
pub use queue::{claim_next, claim_status};
pub use registry::{model, retire, skill};
use rusqlite::{OptionalExtension, params};
use serde::Serialize;
use serde_json::{Value, json};

pub(crate) const START_SESSION: &str = "agent.session.start";
pub(crate) const TARGET_AUTHORIZATION_FORMAT: u32 = artifact::abandonment::FORMAT + 1;

pub(crate) fn launched_session_id(task: &Doc) -> String {
    registry::stable("session", json!([task.owner, "task", task.id]))
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SessionBlueprint {
    goal: String,
    skill_ref: Value,
    model_ref: Value,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    fallback_model_refs: Vec<Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    input_artifacts: Vec<session_inputs::Input>,
    context_policy: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_context_window: Option<u8>,
    max_turns: u32,
}

fn session_limits(goal: &str, context_policy: &str, max_turns: u32) -> Result<()> {
    require(
        (1..=8192).contains(&goal.len())
            && (1..=32).contains(&max_turns)
            && matches!(context_policy, "ReferencesOnly" | "LocalToolResults"),
        "InvalidArgument",
        "invalid session context or budget",
    )
}

fn validate_session_inputs(
    inputs: &[session_inputs::Input],
    fallback_models: &[Value],
) -> Result<()> {
    session_inputs::validate(inputs)?;
    require(
        inputs.is_empty() || fallback_models.is_empty(),
        "UnsupportedCapability",
        "artifact inputs require a fixed model without fallback",
    )
}

impl SessionBlueprint {
    pub(crate) fn validate(&self) -> Result<()> {
        let _: psios_api::ResourceRef = decode(&self.skill_ref)?;
        let _: psios_api::ResourceRef = decode(&self.model_ref)?;
        session_limits(&self.goal, &self.context_policy, self.max_turns)?;
        tool_context::validate(self.tool_context_window)?;
        fallback::validate(
            &self.model_ref,
            &self.fallback_model_refs,
            &self.context_policy,
        )?;
        validate_session_inputs(&self.input_artifacts, &self.fallback_model_refs)
    }

    pub(crate) fn model(&self, db: &Db<'_>) -> Result<Doc> {
        registry::pinned(db, &self.model_ref, "Model")
    }

    pub(crate) fn fallback_models(&self, db: &Db<'_>) -> Result<Vec<Doc>> {
        self.fallback_model_refs
            .iter()
            .map(|r| registry::pinned(db, r, "Model"))
            .collect()
    }

    pub(crate) fn skill(&self, db: &Db<'_>) -> Result<Doc> {
        registry::pinned(db, &self.skill_ref, "Skill")
    }

    fn opening(&self, task: &Doc) -> Result<Value> {
        let mut input = serde_json::to_value(self)?;
        input["key"] = json!(task.id);
        input["delegation_id"] = task.spec["delegation_ref"]["resource_id"].clone();
        input["provider_queue"] = json!(true);
        Ok(input)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Open {
    key: String,
    goal: String,
    trigger_signal_ref: Option<Value>,
    delegation_id: String,
    skill_ref: Value,
    model_ref: Value,
    #[serde(default)]
    fallback_model_refs: Vec<Value>,
    context_policy: String,
    tool_context_window: Option<u8>,
    max_turns: u32,
    #[serde(default)]
    provider_queue: bool,
    #[serde(default)]
    input_artifacts: Vec<session_inputs::Input>,
}
fn state(d: &Doc) -> &str {
    d.body["lifecycle"].as_str().unwrap_or("")
}
fn response(d: &Doc) -> Value {
    json!({"reference":d.reference(),"session":d.body})
}

fn check_principal_capacity(db: &Db<'_>, actor: &str) -> Result<()> {
    const MAX_ACTIVE_SESSIONS: u32 = 32;
    let count: u32 = db.c.query_row(
        "SELECT count(*) FROM current WHERE owner=?1 AND kind='Session'
         AND body->>'lifecycle' NOT IN ('Failed','Succeeded','Cancelled')",
        [actor],
        |row| row.get(0),
    )?;
    require(
        count < MAX_ACTIVE_SESSIONS,
        "QuotaExceeded",
        "active sessions per principal exceeded",
    )
}

fn deps(db: &Db<'_>, s: &Doc) -> Result<(Doc, Doc, Doc)> {
    require(
        s.body["checkpoint_version"] == "1",
        "SchemaVersionUnsupported",
        "unsupported session checkpoint",
    )?;
    policy::active(db, &s.owner)?;
    let did = s.spec["delegation_id"].as_str().unwrap();
    let d = policy::delegation(db, &s.owner, did, "session.run")?;
    for action in ["task.read", "task.submit"] {
        policy::delegation(db, &s.owner, did, action)?;
    }
    let skill = registry::pinned(db, &s.spec["skill_ref"], "Skill")?;
    let model = registry::pinned(db, &s.spec["model_ref"], "Model")?;
    let scope = d.reference();
    policy::tool_scope(db, &scope, &skill.id)?;
    policy::tool_scope(db, &scope, &model.id)?;
    for (tool, reference) in skill.spec["tool_refs"].as_object().unwrap() {
        policy::delegation(db, &s.owner, did, tool)?;
        require(
            db.of(&format!("tool-{tool}"), "Capability")?.reference() == *reference,
            "PreconditionFailed",
            "tool implementation changed",
        )?;
    }
    let provider = model.spec["provider_principal_id"].as_str().unwrap();
    policy::active(db, provider)?;
    policy::can_target(db, provider, "model.serve", &model.id)?;
    Ok((d, skill, model))
}
pub fn open(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    open_session(db, actor, p, None, None)
}

pub(crate) fn open_for_task(
    db: &Db<'_>,
    task: &Doc,
    blueprint: &SessionBlueprint,
) -> Result<Value> {
    let p = blueprint.opening(task)?;
    let join = session_join::launch(db, task)?;
    let admitted = open_session(db, &task.owner, &p, Some(task), join.as_ref())?;
    Ok(json!({"session_ref":admitted["reference"]}))
}

fn open_session(
    db: &Db<'_>,
    actor: &str,
    p: &Value,
    origin_task: Option<&Doc>,
    join: Option<&session_join::Binding>,
) -> Result<Value> {
    let o: Open = decode(p)?;
    label(&o.key)?;
    label(&o.delegation_id)?;
    session_limits(&o.goal, &o.context_policy, o.max_turns)?;
    tool_context::validate(o.tool_context_window)?;
    fallback::validate(&o.model_ref, &o.fallback_model_refs, &o.context_policy)?;
    validate_session_inputs(&o.input_artifacts, &o.fallback_model_refs)?;
    let with_inputs = !o.input_artifacts.is_empty();
    let context_window = o.tool_context_window.or(with_inputs.then_some(1));
    let d = policy::delegation(db, actor, &o.delegation_id, "session.run")?;
    if with_inputs && let Some(task) = origin_task {
        require(
            task.spec["delegation_ref"] == d.reference(),
            "PermissionDenied",
            "session launch delegation changed",
        )?;
        session_inputs::require_task_holds(db.c, task, &o.input_artifacts)?;
    }
    let mut spec = p.clone();
    if let Some(join) = join {
        session_join::stamp(&mut spec, join)?;
    }
    if with_inputs {
        spec["tool_context_window"] = json!(context_window);
    }
    let sid = if let Some(task) = origin_task {
        spec["origin_task_ref"] = task.reference();
        launched_session_id(task)
    } else {
        registry::stable("session", json!([actor, o.key]))
    };
    if let Some(existing) = db.find(&sid)? {
        require(
            existing.spec == spec,
            "IdempotencyConflict",
            "session key already bound",
        )?;
        return Ok(response(&existing));
    }
    check_principal_capacity(db, actor)?;
    if o.provider_queue {
        db.cfg.check_admission_space()?;
        let model = registry::pinned(db, &o.model_ref, "Model")?;
        queue::check_capacity(db, &model.id)?;
    }
    if with_inputs {
        db.cfg.check_admission_space()?;
    }
    let mut state = json!({"lifecycle":"AwaitingModel","checkpoint_version":"1",
      "turn":0,"goal":o.goal,"skill_ref":o.skill_ref,"model_ref":o.model_ref,"context_policy":o.context_policy,
      "budget_ref":d.body["budget_ref"],"delegation_ref":d.reference(),"max_turns":o.max_turns,"last_task":null,"current_lease":null});
    if let Some(task) = origin_task {
        state["origin_task_ref"] = task.reference();
    }
    if !o.fallback_model_refs.is_empty() {
        state["fallback_model_refs"] = json!(o.fallback_model_refs);
    }
    if let Some(window) = context_window {
        state["tool_context_window"] = json!(window);
        state["tool_context_refs"] = json!([]);
    }
    let session = db.create("Session", &sid, actor, spec, state)?;
    if let (Some(binding), Some(task)) = (join, origin_task) {
        session_join::seal_launch(db, binding, task, &session)?;
    }
    let (_, skill, model) = deps(db, &session)?;
    fallback::check_open(db, &session, &model, &o.fallback_model_refs)?;
    if with_inputs {
        session_inputs::admit(db, &session)?;
        context(db, &session, &skill, &model)?;
    }
    if let Some(r) = o.trigger_signal_ref {
        mail::consume(db, actor, &r, &session.id)?;
    }
    Ok(response(&session))
}
pub fn get(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: ById = decode(p)?;
    let s = db.of(&p.id, "Session")?;
    policy::owned(actor, &s)?;
    policy::can(db, actor, "task.read")?;
    Ok(response(&s))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Extend {
    id: String,
    expected_resource_version: String,
    max_turns: u32,
}
pub fn extend(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: Extend = decode(p)?;
    let s = db.of(&p.id, "Session")?;
    policy::owned(actor, &s)?;
    deps(db, &s)?;
    s.cas(&p.expected_resource_version)?;
    require(
        p.max_turns <= 32 && u64::from(p.max_turns) > s.body["max_turns"].as_u64().unwrap(),
        "InvalidArgument",
        "invalid new turn limit",
    )?;
    // Non-operator pause reasons stay on Cancelled records, so turn-limit extension
    // must require an active Paused session with Known outcome before resuming it.
    let turn_limit_paused = state(&s) == "Paused"
        && s.body["pause_reason"] == "ModelTurnLimit"
        && s.body["outcome_knowledge"] == "Known";
    require(
        matches!(state(&s), "AwaitingModel" | "ModelInFlight" | "WaitingTask")
            || turn_limit_paused
            || pause::parked(&s)
            || inference::not_started(&s),
        "PreconditionFailed",
        "session cannot be extended",
    )?;
    let mut b = s.body.clone();
    b["max_turns"] = json!(p.max_turns);
    if turn_limit_paused {
        b["lifecycle"] = json!("AwaitingModel");
        b.as_object_mut().unwrap().remove("pause_reason");
    }
    Ok(response(&db.status(&s, b)?))
}
pub fn history(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: ById = decode(p)?;
    let s = db.of(&p.id, "Session")?;
    policy::owned(actor, &s)?;
    policy::can(db, actor, "task.read")?;
    let mut turns=db.c.prepare("SELECT t.turn,t.lease,t.expires,t.task,t.receipt,
        CASE WHEN ?2 THEN c.context_digest END,i.receipt
        FROM session_turns t LEFT JOIN model_context_snapshots c ON c.lease=t.lease
        LEFT JOIN model_inference_leases i ON i.lease=t.lease
        WHERE t.session=?1 ORDER BY t.turn")?
        .query_map(params![s.id, tool_context::enabled(&s)],|r| {
            let mut view = json!({"turn":r.get::<_,u32>(0)?,"lease_id":r.get::<_,String>(1)?,"expires_at":r.get::<_,String>(2)?,
                "task_id":r.get::<_,Option<String>>(3)?,"decision":r.get::<_,Option<Value>>(4)?});
            if let Some(digest) = r.get::<_,Option<String>>(5)? {
                view["context_digest"] = json!(digest);
            }
            if let Some(failure) = r.get::<_,Option<Value>>(6)? {
                view["inference_failure"] = failure;
            }
            Ok(view)
        })?.collect::<rusqlite::Result<Vec<_>>>()?;
    for turn in &mut turns {
        let lease = turn["lease_id"]
            .as_str()
            .ok_or_else(|| err("RecoveryRequired", "model history is missing its lease ID"))?;
        rejected_decision::verify_receipt(db.c, &s.id, lease, &turn["decision"])?;
        if let Some(observation) = late_decision::receipt(db.c, lease)? {
            turn["late_decision_observation"] = observation;
        }
    }
    let tasks=db.c.prepare("SELECT task,turn,attempt FROM session_tasks WHERE session=?1 ORDER BY turn,attempt")?
       .query_map([&s.id],|r|Ok(json!({"task_id":r.get::<_,String>(0)?,"turn":r.get::<_,u32>(1)?,"attempt":r.get::<_,u32>(2)?})))?.collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(json!({"session_ref":s.reference(),"turns":turns,"tasks":tasks}))
}
pub fn resume(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: Conditional = decode(p)?;
    let session = db.of(&p.id, "Session")?;
    policy::owned(actor, &session)?;
    session.cas(&p.expected_resource_version)?;
    let not_started = inference::not_started(&session);
    let operator_paused = pause::parked(&session);
    require(
        state(&session) == "Paused"
            && (operator_paused
                || not_started
                || artifact::is_content_unavailable(
                    session.body["pause_reason"].as_str().unwrap_or_default(),
                )),
        "PreconditionFailed",
        "session is not operator-paused or waiting for a retryable outcome",
    )?;
    let (_, skill, model) = deps(db, &session)?;
    if not_started {
        inference::check_resume(db, &session, &model)?;
    }
    if operator_paused {
        require(
            has_turn(&session),
            "QuotaExceeded",
            "session turn limit reached",
        )?;
    }
    context(db, &session, &skill, &model)?;
    let mut body = session.body.clone();
    body["lifecycle"] = json!("AwaitingModel");
    if operator_paused {
        pause::clear(&mut body);
    } else {
        body.as_object_mut().unwrap().remove("pause_reason");
    }
    if not_started {
        body.as_object_mut()
            .unwrap()
            .remove("model_inference_failure");
        body.as_object_mut().unwrap().remove("outcome_knowledge");
    }
    let updated = db.status(&session, body)?;
    db.audit(actor, "Session.Resume", Some(&session.id), "Resumed")?;
    Ok(response(&updated))
}

pub fn cancel(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: Conditional = decode(p)?;
    let s = db.of(&p.id, "Session")?;
    policy::owned(actor, &s)?;
    // Closing an owner's cancellation scope remains available after the delegation is withdrawn.
    s.cas(&p.expected_resource_version)?;
    if matches!(state(&s), "Succeeded" | "Failed" | "Cancelled") {
        return Ok(response(&s));
    }
    if let Some(cancelled) = inference::cancel(db, &s, actor)? {
        return Ok(response(&cancelled));
    }
    let mut b = s.body.clone();
    b["lifecycle"] = json!("Cancelled");
    b["current_lease"] = Value::Null;
    pause::clear(&mut b);
    let cancelled = db.status(&s, b)?;
    if let Some(task) = s.body["last_task"].as_str() {
        broker::cancel_task(db, actor, &db.of(task, "Task")?)?;
    }
    Ok(response(&db.get(&cancelled.id)?))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Claim {
    session_id: String,
    key: String,
    #[serde(default)]
    accepts_session_inputs: bool,
}
fn provider_model(db: &Db<'_>, s: &Doc, actor: &str) -> Result<Doc> {
    let m = db.resolve(&s.spec["model_ref"])?;
    require(
        m.kind == "Model" && m.spec["provider_principal_id"] == actor,
        "PermissionDenied",
        "session bound to another provider",
    )?;
    policy::can_target(db, actor, "model.serve", &m.id)?;
    Ok(m)
}

fn provider(db: &Db<'_>, s: &Doc, actor: &str) -> Result<(Doc, Doc, Doc)> {
    provider_model(db, s, actor)?;
    deps(db, s)
}
fn context(db: &Db<'_>, s: &Doc, skill: &Doc, model: &Doc) -> Result<Value> {
    if tool_context::enabled(s) {
        return tool_context::build(db, s, skill, model);
    }
    let task = default_context::latest_task(db.c, s)?;
    default_context::build(db.c, Some(db), s, skill, model, task.as_ref())
}
pub fn claim(db: &Db<'_>, actor: &str, p: &Value) -> Result<Result<Value>> {
    let p: Claim = decode(p)?;
    label(&p.key)?;
    let s = db.of(&p.session_id, "Session")?;
    let dependencies = provider(db, &s, actor)?;
    let (_, skill, model) = &dependencies;
    let clock = lease::Clock::sample()?;
    let expired = inference::expire_addressed(db, &s, &clock)?;
    let session = expired.as_ref().unwrap_or(&s);
    if let Some(previous) = replay_claim(
        db,
        session,
        skill,
        model,
        &clock,
        &p.key,
        p.accepts_session_inputs,
    )? {
        return Ok(Ok(previous));
    }
    if session.body["pause_reason"] == "ModelOutcomeUnknown" {
        let failure = err(
            "OutcomeUnknown",
            "prior model inference must be resolved before starting another turn",
        );
        // Keep the expiry write even when the requesting provider used a new key.
        return if expired.is_some() {
            Ok(Err(failure))
        } else {
            Err(failure)
        };
    }
    session_join::execution(db, session, &clock)?;
    if work_admission::draining(db)? {
        return Ok(Err(work_admission::closed()));
    }
    require(
        state(&s) == "AwaitingModel" || (state(&s) == "ModelInFlight" && !clock.current(db, &s)?),
        "Conflict",
        "session already leased, waiting for a task or closed",
    )?;
    session_inputs::require_provider(&s, p.accepts_session_inputs)?;
    db.cfg.check_admission_space()?;
    require(
        model_has_slot(db, &clock, model)?,
        "QueueFull",
        "model provider concurrency exhausted",
    )?;
    require(has_turn(&s), "QuotaExceeded", "session turn limit reached")?;
    let ctx = context(db, &s, skill, model)?;
    let result = allocate_turn(db, &s, &dependencies, &clock, &p.key, false, ctx)?
        .map_err(model_time::ClaimRefusal::error)?;
    Ok(Ok(result))
}

fn lease_info(
    lease: &str,
    expires: &str,
    turn: u32,
    ctx: Value,
    recovered: bool,
    digest: Option<&str>,
) -> Value {
    let mut result = json!({"lease_id":lease,"expires_at":expires,"turn":turn,"context":ctx,
                            "recovered":recovered,"usage_format":"tokens.v1"});
    if let Some(digest) = digest {
        result["context_digest"] = json!(digest);
    }
    result
}

fn replay_claim(
    db: &Db<'_>,
    s: &Doc,
    skill: &Doc,
    model: &Doc,
    clock: &lease::Clock,
    key: &str,
    accepts_session_inputs: bool,
) -> Result<Option<Value>> {
    let previous: Option<(String, String, u32, Option<Value>)> = db.c.query_row(
        "SELECT lease,expires,turn,receipt FROM session_turns WHERE session=?1 AND claim_key=?2",
        params![s.id, key],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
    ).optional()?;
    let Some((lease, until, turn, receipt)) = previous else {
        return Ok(None);
    };
    if let Some(receipt) = receipt {
        rejected_decision::verify_receipt(db.c, &s.id, &lease, &receipt)?;
        return Ok(Some(json!({"turn":turn,"completed":receipt})));
    }
    if let Some(receipt) = inference::failure_receipt(db.c, &lease)? {
        return Ok(Some(json!({"turn":turn,"completed":receipt})));
    }
    require(
        state(s) == "ModelInFlight" && s.body["current_lease"] == lease && clock.current(db, s)?,
        "Fenced",
        "model lease no longer current",
    )?;
    session_join::execution(db, s, clock)?;
    provider_authority::require_current(db, s, model, &lease)?;
    session_inputs::require_provider(s, accepts_session_inputs)?;
    let (ctx, digest) =
        if let Some((ctx, digest)) = tool_context::replay(db, s, skill, model, &lease, turn)? {
            (ctx, tool_context::enabled(s).then_some(digest))
        } else {
            (
                default_context::replay_legacy(db, s, skill, model, &lease, turn)?,
                None,
            )
        };
    let mut result = lease_info(&lease, &until, turn, ctx, true, digest.as_deref());
    let usage = reserved_usage(db, s, &lease)?;
    if let Some(timing) = usage.body.get("lease_timing") {
        require(
            usage.kind == "ModelUsage"
                && usage.owner == s.owner
                && usage.body["session_id"] == s.id
                && usage.body["call_id"] == lease
                && usage.body["model_ref"] == model.reference(),
            "RecoveryRequired",
            "model lease timing has no matching reservation",
        )?;
        result["lease_timing"] = timing.clone();
    }
    inference::decorate_claim(db, model, &lease, &mut result)?;
    Ok(Some(result))
}

fn model_has_slot(db: &Db<'_>, clock: &lease::Clock, model: &Doc) -> Result<bool> {
    let active = lease::model_slots(db, clock, &model.id)?;
    Ok(u64::from(active) < model.spec["max_in_flight"].as_u64().unwrap_or(4))
}

fn has_turn(s: &Doc) -> bool {
    s.body["turn"].as_u64().unwrap() < s.body["max_turns"].as_u64().unwrap()
}

pub(crate) fn model_tool_lease_live(db: &Db<'_>, session: &Doc) -> Result<bool> {
    lease::Clock::sample()?.current(db, session)
}

// Budget pressure is a scheduling decision. Persistence errors roll back the
// lease, the call charge and the time reservation together.
fn allocate_turn(
    db: &Db<'_>,
    s: &Doc,
    dependencies: &(Doc, Doc, Doc),
    clock: &lease::Clock,
    key: &str,
    queued: bool,
    ctx: Value,
) -> Result<std::result::Result<Value, model_time::ClaimRefusal>> {
    let (d, _, m) = dependencies;
    let budget = d.body["budget_ref"]["resource_id"].as_str().unwrap();
    let mut configured_ms = m.spec["lease_seconds"].as_i64().unwrap() * 1000;
    let refreshed = session_join::is_bound(s)
        .then(lease::Clock::sample)
        .transpose()?;
    let clock = refreshed.as_ref().unwrap_or(clock);
    if let Some(deadline) = session_join::execution(db, s, clock)? {
        let stamp = chrono::Utc::now().timestamp_millis();
        let remaining = clock.bounded_utc_ms(db, &s.id, &json!(deadline), stamp)? - stamp;
        configured_ms = configured_ms.min(remaining);
        require(
            configured_ms > 0,
            "DeadlineExceeded",
            "owning workflow deadline passed",
        )?;
    }
    let window = match model_time::window(db, budget, clock, configured_ms)? {
        Ok(window) => window,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let serving_authority = inference::strict(m)
        .then(|| provider_authority::select(db, m))
        .transpose()?;
    let turn = s.body["turn"].as_u64().unwrap() as u32 + 1;
    let lease = id("model-call");
    let deadline_boot = clock.boot.millis + window.millis;
    let until = (chrono::Utc::now() + chrono::Duration::milliseconds(window.millis))
        .to_rfc3339_opts(chrono::SecondsFormat::Millis, true);
    db.c.execute(
        "INSERT INTO session_turns(session,turn,lease,claim_key,expires,boot_id,deadline_boot_ms,queue_model)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
        params![
            s.id,
            turn,
            lease,
            key,
            until,
            clock.boot.boot_id,
            deadline_boot,
            queued.then_some(&m.id),
        ],
    )?;
    window.charge(db, clock, budget, &lease)?;
    let mut b = s.body.clone();
    b["lifecycle"] = json!("ModelInFlight");
    b["turn"] = json!(turn);
    b["current_lease"] = json!(lease);
    b["lease_until"] = json!(until);
    let bytes = canonical(&ctx);
    let digest = sha256(&bytes);
    let mut usage = json!({
        "session_id": s.id, "call_id": lease, "model_ref": m.reference(), "budget_ref": d.body["budget_ref"],
        "input_bytes": bytes.len(), "reserved_calls": 1, "issued_at": now()
    });
    usage["lease_timing"] = json!(psios_api::ModelLeaseTiming::from_authority_clock(
        &clock.boot.boot_id,
        &clock.time_ns,
        deadline_boot,
        window.millis,
    ));
    if window.metered {
        usage["reserved_lease_ms"] = json!(window.millis);
    }
    usage["context_digest"] = json!(digest);
    if !tool_context::enabled(s) {
        // The authority transaction keeps the Task used to build ctx stable.
        let task = default_context::latest_task(db.c, s)?;
        usage[default_context::TASK_REF] = json!(task.as_ref().map(Doc::reference));
    }
    if let Some(binding) = &serving_authority {
        usage["provider_authority_digest"] = json!(binding.digest());
        b[rejected_decision::OFFER] =
            json!(psios_api::ModelDecisionRejectionPolicy::UndeclaredToolV1);
    }
    let usage = db.record("ModelUsage", &s.owner, usage)?;
    tool_context::bind(db, s, &lease, &usage, &digest)?;
    b["current_usage_ref"] = usage.reference();
    let issued = db.status(s, b)?;
    inference::bind(
        db,
        &issued,
        m,
        clock,
        deadline_boot,
        serving_authority.as_ref(),
    )?;
    let public_digest = tool_context::enabled(s).then_some(digest.as_str());
    let mut result = lease_info(&lease, &until, turn, ctx, false, public_digest);
    result["lease_timing"] = usage.body["lease_timing"].clone();
    inference::decorate_claim(db, m, &lease, &mut result)?;
    Ok(Ok(result))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Respond {
    session_id: String,
    lease_id: String,
    decision: Value,
    usage: Option<ModelTokenUsage>,
    decision_rejection_policy: Option<psios_api::ModelDecisionRejectionPolicy>,
}
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Decision {
    Tool { tool: String, input: Value },
    Finish { summary: String },
    Fail { reason: String },
}
// Older format-5 calls already have a reservation, but its reference was not
// included in their session checkpoint. Accept only an unambiguous match.
fn reserved_usage(db: &Db<'_>, s: &Doc, call: &str) -> Result<Doc> {
    if let Some(reference) = s.body.get("current_usage_ref") {
        return db.resolve(reference);
    }
    let ids =
        db.c.prepare(
            "SELECT id FROM current WHERE kind='ModelUsage' AND owner=?1
            AND body->>'session_id'=?2 AND body->>'call_id'=?3 LIMIT 2",
        )?
        .query_map(params![s.owner, s.id, call], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    require(
        ids.len() == 1,
        "RecoveryRequired",
        "original model reservation unavailable",
    )?;
    db.get(&ids[0])
}

fn settle_usage(
    db: &Db<'_>,
    s: &Doc,
    model: &Doc,
    actor: &str,
    call: &str,
    tokens: Option<ModelTokenUsage>,
    elapsed_ms: Option<i64>,
) -> Result<Value> {
    let usage = reserved_usage(db, s, call)?;
    require(
        usage.kind == "ModelUsage"
            && usage.owner == s.owner
            && usage.body["call_id"] == call
            && usage.body["reserved_calls"] == 1
            && usage
                .body
                .get("budget_ref")
                .is_none_or(|r| *r == s.body["budget_ref"])
            && usage.body["session_id"] == s.id
            && usage.body["model_ref"] == model.reference()
            && usage.body.get("reported_tokens").is_none()
            && usage.body.get("authority_elapsed_lease_ms").is_none(),
        "RecoveryRequired",
        "model reservation mismatch",
    )?;
    let mut body = usage.body.clone();
    body["budget_ref"] = s.body["budget_ref"].clone();
    if let Some(tokens) = tokens {
        body["reported_tokens"] = json!(tokens);
        body["measurement_source"] = json!("ProviderReported");
        body["provider_principal_id"] = json!(actor);
        body["reported_at"] = json!(now());
    }
    if let Some(elapsed) = elapsed_ms {
        body["authority_elapsed_lease_ms"] = json!(elapsed);
        body["lease_measurement_source"] = json!("LinuxBoottime");
    }
    Ok(db.status(&usage, body)?.reference())
}

pub fn respond(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let p: Respond = decode(p)?;
    let s = db.of(&p.session_id, "Session")?;
    if s.body["successor_ref"].is_object() {
        provider_model(db, &s, actor)?;
        let pending: bool = db.c.query_row(
            "SELECT EXISTS(SELECT 1 FROM session_turns WHERE session=?1 AND lease=?2 AND receipt IS NULL)",
            params![s.id,p.lease_id],
            |row| row.get(0),
        )?;
        require(
            !pending,
            "Fenced",
            "the model lease was closed by a session handoff",
        )?;
    }
    let (delegation, skill, model) = provider(db, &s, actor)?;
    let bytes = canonical(&p.decision);
    require(
        bytes.len() as u64 <= model.spec["max_output_bytes"].as_u64().unwrap(),
        "QuotaExceeded",
        "provider output exceeds registered bound",
    )?;
    let hash = sha256(&bytes);
    let prior:Option<(String,Value)>=db.c.query_row("SELECT decision_digest,receipt FROM session_turns WHERE lease=?1 AND session=?2 AND receipt IS NOT NULL",
        params![p.lease_id,s.id],|r|Ok((r.get(0)?,r.get(1)?))).optional()?;
    if let Some((old, receipt)) = prior {
        rejected_decision::verify_receipt(db.c, &s.id, &p.lease_id, &receipt)?;
        let previous_usage = receipt
            .get("usage_ref")
            .map(|r| db.resolve(r))
            .transpose()?;
        let prior_tokens = previous_usage
            .as_ref()
            .and_then(|d| d.body.get("reported_tokens"));
        let supplied = p.usage.map(|u| json!(u));
        require(
            old == hash
                && prior_tokens == supplied.as_ref()
                && (receipt.get("rejection").is_none()
                    || receipt["rejection"]["policy"] == json!(p.decision_rejection_policy)),
            "IdempotencyConflict",
            "lease already bound to another decision",
        )?;
        return Ok(receipt);
    }
    let clock = lease::Clock::sample()?;
    require(
        state(&s) == "ModelInFlight"
            && s.body["current_lease"] == p.lease_id
            && clock.current(db, &s)?,
        "Fenced",
        "model response outside current lease",
    )?;
    provider_authority::require_current(db, &s, &model, &p.lease_id)?;
    session_inputs::live_access(db, &s)?;
    if let Some(requested) = p.decision_rejection_policy {
        require(
            inference::strict(&model)
                && rejected_decision::offer(db.c, &p.lease_id, &model)? == Some(requested),
            "UnsupportedCapability",
            "known tool rejection was not offered for this strict lease",
        )?;
    }
    let mut b = s.body.clone();
    let mut task = None;
    let mut rejection = None;
    match decode::<Decision>(&p.decision)? {
        Decision::Tool { tool, .. } if skill.spec["tool_refs"].get(&tool).is_none() => {
            let policy = p
                .decision_rejection_policy
                .ok_or_else(|| err("PermissionDenied", "tool not declared by pinned skill"))?;
            rejection = Some(rejected_decision::record(
                &mut b,
                policy,
                &p.lease_id,
                &tool,
                &hash,
                bytes.len(),
            ));
        }
        Decision::Tool { tool, input } => {
            let mut request = json!({"tool":tool,"input":input,"key":p.lease_id,"delegation_id":s.spec["delegation_id"]});
            if let Some(deadline) = session_join::execution(db, &s, &clock)? {
                request["deadline_at"] = json!(deadline);
            }
            let request = broker::prepare_claimed_model(db, &s.owner, &request, &p.lease_id)?;
            let receipt = broker::submit_claimed_model_tool(db, &s, &p.lease_id, &request)?;
            task = receipt["task_id"].as_str().map(str::to_owned);
            b["last_task"] = receipt["task_id"].clone();
            b["lifecycle"] = json!("WaitingTask");
        }
        Decision::Finish { summary } => {
            require(!summary.is_empty(), "InvalidArgument", "empty final report")?;
            b["lifecycle"] = json!("Succeeded");
            b["summary"] = json!(summary);
        }
        Decision::Fail { reason } => {
            require(
                !reason.is_empty(),
                "InvalidArgument",
                "empty failure reason",
            )?;
            b["lifecycle"] = json!("Failed");
            b["reason"] = json!(reason);
        }
    }
    let budget = delegation.body["budget_ref"]["resource_id"]
        .as_str()
        .unwrap();
    let elapsed = model_time::settle(db, &clock, &p.lease_id, budget)?;
    let usage_ref = if p.usage.is_some() || elapsed.is_some() {
        Some(settle_usage(
            db,
            &s,
            &model,
            actor,
            &p.lease_id,
            p.usage,
            elapsed,
        )?)
    } else {
        None
    };
    b["current_lease"] = Value::Null;
    b.as_object_mut().unwrap().remove("current_usage_ref");
    b.as_object_mut().unwrap().remove(rejected_decision::OFFER);
    let saved = db.status(&s, b)?;
    let mut receipt = json!({"session_ref":saved.reference(),"task_id":task,"decision_digest":hash,"output_bytes":bytes.len(),"lifecycle":state(&saved)});
    if let Some(reference) = usage_ref {
        receipt["usage_ref"] = reference;
    }
    if let Some(rejection) = rejection {
        receipt["rejection"] = rejection;
        receipt["outcome_knowledge"] = json!("Known");
        db.audit(actor, "Model.Respond", Some(&s.id), "ToolNotDeclared")?;
    }
    db.c.execute("UPDATE session_turns SET task=?1,decision_digest=?2,receipt=?3 WHERE session=?4 AND lease=?5",
      params![task,hash,receipt,s.id,p.lease_id])?;
    inference::responded(db, &model, &p.lease_id)?;
    if let Some(task) = &task {
        db.c.execute(
            "INSERT INTO session_tasks VALUES(?1,?2,?3,1)",
            params![task, s.id, s.body["turn"].as_i64()],
        )?;
    }
    Ok(receipt)
}
pub fn task_closed(db: &Db<'_>, t: &Doc) -> Result<()> {
    if let Some(sid) = session_for_task(db, &t.id)? {
        let s = db.of(&sid, "Session")?;
        if s.body["last_task"] != t.id {
            return Ok(());
        }
        let mut b = s.body.clone();
        b["task_ref"] = t.reference();
        b["result"] = t.body["result"].clone();
        b["outcome_knowledge"] = t.body["outcome_knowledge"].clone();
        let parked = pause::reached(&s, t, &mut b);
        if state(&s) != "Cancelled" {
            b["lifecycle"] = json!(if t.body["outcome_knowledge"] == "Unknown" || parked {
                "Paused"
            } else if t.body["lifecycle"] == "Succeeded" && s.body["turn"] == s.body["max_turns"] {
                b["pause_reason"] = json!("ModelTurnLimit");
                "Paused"
            } else if t.body["lifecycle"] == "Succeeded" {
                "AwaitingModel"
            } else if t.body["lifecycle"] == "Cancelled" {
                "Cancelled"
            } else {
                "Failed"
            });
        }
        tool_context::remember(db, &s, t, &mut b)?;
        db.status(&s, b)?;
    }
    Ok(())
}
pub(crate) fn session_for_task(db: &Db<'_>, tid: &str) -> Result<Option<String>> {
    Ok(db
        .c
        .query_row(
            "SELECT session FROM session_tasks WHERE task=?1",
            [tid],
            |r| r.get(0),
        )
        .optional()?)
}
pub(crate) fn retains_result(db: &Db<'_>, task: &Doc) -> Result<bool> {
    if fallback::retains_result(db, &task.id)? {
        return Ok(true);
    }
    let Some(id) = session_for_task(db, &task.id)? else {
        return Ok(false);
    };
    let session = db.of(&id, "Session")?;
    require(
        session.owner == task.owner,
        "RecoveryRequired",
        "session owner disagrees with its tool task",
    )?;
    if session.spec["context_policy"] != "LocalToolResults"
        || matches!(state(&session), "Failed" | "Succeeded" | "Cancelled")
    {
        return Ok(false);
    }
    if tool_context::enabled(&session) {
        return tool_context::retained(&session, task);
    }
    Ok(session.body["last_task"] == task.id)
}
pub fn snapshot(db: &Db<'_>, t: &Doc, plan: &Doc, artifacts: &[Value]) -> Result<Value> {
    let mut b = json!({"runtime":"psios.local.task.v2","checkpoint_version":"1","input_ref":t.spec["input_ref"],
        "plan_ref":plan.reference(),"plan_digest":plan.body["plan_digest"],"tool_refs":plan.body["runtime_refs"],
        "preconditions":plan.body["preconditions"],"delegation_ref":t.spec["delegation_ref"],"budget_ref":t.spec["budget_ref"],
        "cancel_scope_id":t.spec["cancel_scope_id"],"authorization_epoch":db.meta("epoch")?,"recovery_incarnation":db.incarnation});
    if !artifacts.is_empty() {
        b["required_artifact_refs"] = json!(artifacts);
    }
    if let Some(sid) = session_for_task(db, &t.id)? {
        let s = db.of(&sid, "Session")?;
        // The broker has already validated this checkpoint in preflight.
        b["session_ref"] = s.reference();
        b["skill_ref"] = s.spec["skill_ref"].clone();
        b["model_ref"] = s.spec["model_ref"].clone();
        b["turn"] = s.body["turn"].clone();
    }
    Ok(db.record("ExecutionSnapshot", &t.owner, b)?.reference())
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RetryTask {
    id: String,
    expected_resource_version: String,
    task_id: String,
    key: String,
}
pub fn retry_task(db: &Db<'_>, actor: &str, p: &Value) -> Result<Value> {
    let req: RetryTask = decode(p)?;
    label(&req.key)?;
    let s = db.of(&req.id, "Session")?;
    require(
        s.owner == actor,
        "PermissionDenied",
        "only session principal may retry its task",
    )?;
    let (_, _, model) = deps(db, &s)?;
    let previous = db.of(&req.task_id, "Task")?;
    require(
        session_for_task(db, &previous.id)?.as_deref() == Some(&s.id),
        "PermissionDenied",
        "retry target belongs to another session",
    )?;
    // Receipt replay may arrive after the retried child finished. Bind it to this parent and key.
    let prior: Option<String> =
        db.c.query_row(
            "SELECT j.task FROM session_tasks j JOIN current t ON t.id=j.task
        WHERE j.session=?1 AND t.body->>'retry_of_task_id'=?2 AND t.spec->>'idempotency_key'=?3",
            params![s.id, previous.id, req.key],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(id) = prior {
        return Ok(json!({"task_id":id,"deduplicated":true}));
    }
    session_join::execution(db, &s, &lease::Clock::sample()?)?;
    s.cas(&req.expected_resource_version)?;
    require(
        state(&s) == "Failed" && s.body["last_task"] == req.task_id,
        "PreconditionFailed",
        "session has no failed current task",
    )?;
    let (turn, attempt): (u32, u32) = db.c.query_row(
        "SELECT turn,attempt FROM session_tasks WHERE task=?1",
        [&previous.id],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    require(
        attempt < 3,
        "QuotaExceeded",
        "turn tool retry limit exhausted",
    )?;
    check_principal_capacity(db, actor)?;
    if s.spec["provider_queue"] == true {
        queue::check_capacity(db, &model.id)?;
    }
    let mut b = s.body.clone();
    tool_context::prepare_retry(db, &s, &model, &previous, turn, &mut b)?;
    session_inputs::admit(db, &s)?;
    let accepted = broker::retry_in_session(
        db,
        actor,
        &json!({"id":previous.id,"expected_resource_version":previous.version(),"key":req.key}),
    )?;
    let task = accepted["task_id"].as_str().unwrap();
    db.c.execute(
        "INSERT INTO session_tasks VALUES(?1,?2,?3,?4)",
        params![task, s.id, turn, attempt + 1],
    )?;
    b["last_task"] = json!(task);
    b["lifecycle"] = json!("WaitingTask");
    b["result"] = Value::Null;
    b["task_ref"] = Value::Null;
    b["outcome_knowledge"] = json!("NotStarted");
    db.status(&s, b)?;
    Ok(json!({"task_id":task,"deduplicated":false}))
}
pub fn check_dispatch(db: &Db<'_>, t: &Doc) -> Result<()> {
    if let Some(sid) = session_for_task(db, &t.id)? {
        let s = db.of(&sid, "Session")?;
        deps(db, &s)?;
        session_join::execution(db, &s, &lease::Clock::sample()?)?;
        require(
            state(&s) == "WaitingTask" && s.body["last_task"] == t.id,
            "Fenced",
            "session closed before dispatch",
        )?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extend_rejects_cancelled_and_unknown_turn_limit_sessions_while_resuming_paused_known() {
        let directory = tempfile::tempdir().unwrap();
        let cfg = Config::local(&directory.path().join("core"));
        Store::init(&cfg).unwrap();
        let mut store = Store::open(cfg.clone()).unwrap();
        let actor = policy::OWNER;

        let (cancelled_id, resumed_id) = store
            .transaction("extend-turn-limit-setup", |db| {
                let grant = policy::grant(
                    db,
                    actor,
                    &json!({
                        "principal_id": actor,
                        "actions": ["model.serve", "session.run", "task.submit", "task.read", "system.status"],
                        "model_calls": 6,
                        "units": 4,
                        "ttl_seconds": 180,
                    }),
                )?;
                let model_ref = model(
                    db,
                    actor,
                    &json!({
                        "name": "extend-model",
                        "revision": "1",
                        "provider_principal_id": actor,
                        "lease_seconds": 60,
                        "max_context_bytes": 16384,
                        "max_output_bytes": 2048,
                    }),
                )?;
                let skill_ref = skill(
                    db,
                    actor,
                    &json!({
                        "name": "extend-skill",
                        "version": "1",
                        "license": "0BSD",
                        "source": "fixture",
                        "tools": ["system.status"],
                        "instructions": "Report status.",
                    }),
                )?;
                let create = |key| {
                    open(
                        db,
                        actor,
                        &json!({
                            "goal": "Check turn limit extend rules",
                            "key": key,
                            "model_ref": model_ref,
                            "skill_ref": skill_ref,
                            "delegation_id": grant["delegation_ref"]["resource_id"],
                            "context_policy": "ReferencesOnly",
                            "max_turns": 1,
                            "provider_queue": true,
                        }),
                    )
                };
                let cancelled_session = create("cancelled-turn-limit")?;
                let resumed_session = create("resumed-turn-limit")?;
                let cancelled_id = cancelled_session["reference"]["resource_id"]
                    .as_str()
                    .unwrap()
                    .to_owned();
                let resumed_id = resumed_session["reference"]["resource_id"]
                    .as_str()
                    .unwrap()
                    .to_owned();

                // Consume turn 1 on both queued sessions and expire their non-strict leases
                // so queue::claim_next pauses both at ModelTurnLimit with outcome_knowledge=Known.
                let first = claim_next(db, actor, &json!({"model_ref": model_ref, "key": "turn-1a"}))?;
                let second = claim_next(db, actor, &json!({"model_ref": model_ref, "key": "turn-1b"}))?;
                for lease in [
                    first["lease_id"].as_str().unwrap(),
                    second["lease_id"].as_str().unwrap(),
                ] {
                    db.c.execute(
                        "UPDATE session_turns SET deadline_boot_ms=0 WHERE lease=?1",
                        [lease],
                    )?;
                }
                let next = claim_next(db, actor, &json!({"model_ref": model_ref, "key": "pause-both"}))?;
                assert_eq!(next, json!({"available": false}));

                for sid in [&cancelled_id, &resumed_id] {
                    let paused = get(db, actor, &json!({"id": sid}))?;
                    assert_eq!(paused["session"]["lifecycle"], "Paused");
                    assert_eq!(paused["session"]["pause_reason"], "ModelTurnLimit");
                    assert_eq!(paused["session"]["outcome_knowledge"], "Known");
                }

                // Cancel the first session; non-operator pause_reason remains on the record.
                let paused = get(db, actor, &json!({"id": &cancelled_id}))?;
                let cancelled = cancel(
                    db,
                    actor,
                    &json!({
                        "id": &cancelled_id,
                        "expected_resource_version": paused["reference"]["version"],
                    }),
                )?;
                assert_eq!(cancelled["session"]["lifecycle"], "Cancelled");
                assert_eq!(cancelled["session"]["pause_reason"], "ModelTurnLimit");
                assert_eq!(cancelled["session"]["max_turns"], 1);

                // Session.Extend must reject the terminal Cancelled session without mutating it.
                let err = extend(
                    db,
                    actor,
                    &json!({
                        "id": &cancelled_id,
                        "expected_resource_version": cancelled["reference"]["version"],
                        "max_turns": 2,
                    }),
                )
                .unwrap_err();
                assert_eq!(err.0.code, "PreconditionFailed");
                let after = get(db, actor, &json!({"id": &cancelled_id}))?;
                assert_eq!(after["reference"], cancelled["reference"]);
                assert_eq!(after["session"]["lifecycle"], "Cancelled");
                assert_eq!(after["session"]["max_turns"], 1);

                // An active Paused/ModelTurnLimit/Known session still extends and resumes.
                let paused = get(db, actor, &json!({"id": &resumed_id}))?;
                let extended = extend(
                    db,
                    actor,
                    &json!({
                        "id": &resumed_id,
                        "expected_resource_version": paused["reference"]["version"],
                        "max_turns": 2,
                    }),
                )?;
                assert_eq!(extended["session"]["lifecycle"], "AwaitingModel");
                assert_eq!(extended["session"]["max_turns"], 2);
                assert!(extended["session"].get("pause_reason").is_none());

                Ok((cancelled_id, resumed_id))
            })
            .unwrap();

        drop(store);
        Store::verify(&cfg, directory.path(), 64 * 1024 * 1024).unwrap();

        // Defensive invariant: a Paused/ModelTurnLimit record whose outcome_knowledge is not
        // Known must also be rejected rather than incrementing max_turns while staying Paused.
        let mut store = Store::open(cfg).unwrap();
        store
            .transaction("extend-rejects-unknown-turn-limit", |db| {
                let doc = db.of(&resumed_id, "Session")?;
                let mut body = doc.body.clone();
                body["lifecycle"] = json!("Paused");
                body["pause_reason"] = json!("ModelTurnLimit");
                body["outcome_knowledge"] = json!("Unknown");
                let unknown = db.status(&doc, body)?;

                let err = extend(
                    db,
                    actor,
                    &json!({
                        "id": &resumed_id,
                        "expected_resource_version": unknown.version(),
                        "max_turns": 3,
                    }),
                )
                .unwrap_err();
                assert_eq!(err.0.code, "PreconditionFailed");
                let after = db.of(&resumed_id, "Session")?;
                assert_eq!(after.reference(), unknown.reference());
                assert_eq!(after.body["max_turns"], 2);

                // The earlier cancelled session remains untouched across reopen too.
                let still_cancelled = db.of(&cancelled_id, "Session")?;
                assert_eq!(still_cancelled.body["lifecycle"], "Cancelled");
                assert_eq!(still_cancelled.body["max_turns"], 1);
                Ok(())
            })
            .unwrap();
    }
}
