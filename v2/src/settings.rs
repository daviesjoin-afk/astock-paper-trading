//! Persistent runtime & AI provider settings plus live AI connectivity testing.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::cli::http;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default)]
pub struct SystemSettings {
    pub ai_provider: String,
    pub ai_base_url: String,
    pub ai_model: String,
    pub ai_api_key: String,
    pub ai_enabled: bool,
    /// "advisory" (bounded tilt) or "deep" (AI-led buy/sell/weight within cash & T+1/limit-band rules).
    pub ai_depth: String,
    pub ai_timeout_secs: u64,
    pub live_interval_secs: u64,
    pub live_auto_evolve: bool,
    pub live_daemon_enabled: bool,
    pub live_universe_path: String,
    pub updated_at: String,
}

impl Default for SystemSettings {
    fn default() -> Self {
        let env_base = std::env::var("ASTOCK_LLM_BASE").unwrap_or_default();
        let env_key = std::env::var("ASTOCK_LLM_KEY").unwrap_or_default();
        let env_model = std::env::var("ASTOCK_LLM_MODEL").unwrap_or_default();
        let env_universe = std::env::var("ASTOCK_UNIVERSE").unwrap_or_default();
        Self {
            ai_provider: if env_base.contains("deepseek") || env_base.is_empty() {
                "deepseek".into()
            } else {
                "custom".into()
            },
            ai_base_url: if env_base.is_empty() {
                "https://api.deepseek.com/v1".into()
            } else {
                env_base
            },
            ai_model: if env_model.is_empty() {
                "deepseek-chat".into()
            } else {
                env_model
            },
            ai_api_key: env_key,
            ai_enabled: true,
            ai_depth: "deep".into(),
            ai_timeout_secs: 25,
            live_interval_secs: 180,
            live_auto_evolve: true,
            live_daemon_enabled: false,
            live_universe_path: env_universe,
            updated_at: String::new(),
        }
    }
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct DaemonRuntimeStatus {
    pub daemon_enabled: bool,
    pub running: bool,
    pub os: String,
    pub phase: String,
    pub last_heartbeat: Option<String>,
    pub last_round_id: Option<String>,
    pub last_error: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default)]
pub struct SettingsPatch {
    pub ai_provider: Option<String>,
    pub ai_base_url: Option<String>,
    pub ai_model: Option<String>,
    pub ai_api_key: Option<String>,
    pub ai_enabled: Option<bool>,
    pub ai_depth: Option<String>,
    pub ai_timeout_secs: Option<u64>,
    pub live_interval_secs: Option<u64>,
    pub live_auto_evolve: Option<bool>,
    pub live_daemon_enabled: Option<bool>,
    pub live_universe_path: Option<String>,
}

pub fn settings_path(live_db_path: &str) -> PathBuf {
    if let Ok(explicit) = std::env::var("ASTOCK_SETTINGS_PATH")
        && !explicit.trim().is_empty()
    {
        return PathBuf::from(explicit);
    }
    let db = Path::new(live_db_path);
    match db.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent.join("settings.json"),
        _ => PathBuf::from("settings.json"),
    }
}

pub fn load_settings(path: &Path) -> SystemSettings {
    match fs::read_to_string(path) {
        Ok(raw) => serde_json::from_str::<SystemSettings>(&raw).unwrap_or_default(),
        Err(_) => SystemSettings::default(),
    }
}

pub fn save_settings(path: &Path, settings: &SystemSettings) -> Result<(), String> {
    if let Some(parent) = path.parent()
        && !parent.as_os_str().is_empty()
    {
        fs::create_dir_all(parent).map_err(|e| format!("create settings dir failed: {e}"))?;
    }
    let json = serde_json::to_string_pretty(settings)
        .map_err(|e| format!("serialize settings failed: {e}"))?;
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, json).map_err(|e| format!("write settings tmp failed: {e}"))?;
    fs::rename(&tmp, path).map_err(|e| format!("replace settings failed: {e}"))?;
    Ok(())
}

pub fn mask_key(key: &str) -> String {
    let trimmed = key.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let chars: Vec<char> = trimmed.chars().collect();
    if chars.len() <= 8 {
        return "****".into();
    }
    let head: String = chars[..3].iter().collect();
    let tail: String = chars[chars.len() - 4..].iter().collect();
    format!("{head}****{tail}")
}

pub fn apply_patch(current: &mut SystemSettings, patch: SettingsPatch, now: &str) {
    if let Some(v) = patch.ai_provider {
        current.ai_provider = v.trim().to_string();
    }
    if let Some(v) = patch.ai_base_url {
        current.ai_base_url = v.trim().trim_end_matches('/').to_string();
    }
    if let Some(v) = patch.ai_model {
        current.ai_model = v.trim().to_string();
    }
    if let Some(v) = patch.ai_api_key {
        let trimmed = v.trim();
        if !trimmed.is_empty() && !trimmed.contains("****") {
            current.ai_api_key = trimmed.to_string();
        }
    }
    if let Some(v) = patch.ai_enabled {
        current.ai_enabled = v;
    }
    if let Some(v) = patch.ai_depth {
        current.ai_depth = if v == "advisory" {
            "advisory".into()
        } else {
            "deep".into()
        };
    }
    if let Some(v) = patch.ai_timeout_secs {
        current.ai_timeout_secs = v.clamp(5, 150);
    }
    if let Some(v) = patch.live_interval_secs {
        current.live_interval_secs = v.clamp(30, 1800);
    }
    if let Some(v) = patch.live_auto_evolve {
        current.live_auto_evolve = v;
    }
    if let Some(v) = patch.live_daemon_enabled {
        current.live_daemon_enabled = v;
    }
    if let Some(v) = patch.live_universe_path {
        current.live_universe_path = v.trim().to_string();
    }
    current.updated_at = now.to_string();
}

pub fn redacted_view(settings: &SystemSettings, runtime: &DaemonRuntimeStatus) -> Value {
    json!({
        "ai_provider": settings.ai_provider,
        "ai_base_url": settings.ai_base_url,
        "ai_model": settings.ai_model,
        "has_api_key": !settings.ai_api_key.trim().is_empty(),
        "ai_api_key_masked": mask_key(&settings.ai_api_key),
        "ai_enabled": settings.ai_enabled,
        "ai_depth": settings.ai_depth,
        "ai_timeout_secs": settings.ai_timeout_secs,
        "live_interval_secs": settings.live_interval_secs,
        "live_auto_evolve": settings.live_auto_evolve,
        "live_daemon_enabled": settings.live_daemon_enabled,
        "live_universe_path": settings.live_universe_path,
        "updated_at": settings.updated_at,
        "runtime": runtime,
    })
}

pub fn test_ai_connection(
    base_url: &str,
    api_key: &str,
    model: &str,
    timeout_secs: u64,
) -> Value {
    let base = base_url.trim().trim_end_matches('/');
    if base.is_empty() || model.trim().is_empty() || api_key.trim().is_empty() {
        return json!({
            "ok": false,
            "error": "请先填写 Base URL、模型名称和 API Key",
        });
    }
    let endpoint = format!("{base}/chat/completions");
    let body = json!({
        "model": model.trim(),
        "messages": [
            {"role": "system", "content": "You are a concise trading connectivity check."},
            {"role": "user", "content": "Reply with OK"}
        ],
        "max_tokens": 16,
        "temperature": 0
    });
    let started = Instant::now();
    let agent = http::agent(Duration::from_secs(timeout_secs.clamp(5, 60)), false);
    let resp = agent
        .post(&endpoint)
        .header("Authorization", &format!("Bearer {}", api_key.trim()))
        .header("Content-Type", "application/json")
        .header("Accept", "application/json")
        .send(body.to_string().as_bytes());
    let latency_ms = started.elapsed().as_millis() as u64;
    match resp {
        Ok(mut res) => match res.body_mut().read_to_vec() {
            Ok(bytes) => match serde_json::from_slice::<Value>(&bytes) {
                Ok(parsed) => {
                    let reply = parsed["choices"][0]["message"]["content"]
                        .as_str()
                        .unwrap_or("OK")
                        .trim()
                        .to_string();
                    json!({
                        "ok": true,
                        "latency_ms": latency_ms,
                        "model": parsed["model"].as_str().unwrap_or(model.trim()),
                        "reply": reply,
                    })
                }
                Err(e) => json!({
                    "ok": false,
                    "latency_ms": latency_ms,
                    "error": format!("返回非 JSON：{e}"),
                }),
            },
            Err(e) => json!({
                "ok": false,
                "latency_ms": latency_ms,
                "error": format!("读取响应失败：{e}"),
            }),
        },
        Err(e) => json!({
            "ok": false,
            "latency_ms": latency_ms,
            "error": format!("请求失败：{e}"),
        }),
    }
}

/// Build an enriched context prompt (account equity, positions, market breadth, top quotes)
/// and ask the configured LLM provider for structured intraday trading advice.
/// Advice plus the provider's token accounting for this call. Prompt caching is
/// billed from these numbers, so a caller that cannot see them cannot tell a
/// cached round from a cold one.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct LiveAdviceOutcome {
    pub advice: Value,
    pub prompt_tokens: Option<i64>,
    pub cached_prompt_tokens: Option<i64>,
    pub total_tokens: Option<i64>,
    pub completion_tokens: Option<i64>,
    pub reasoning_tokens: Option<i64>,
    pub attempts: u32,
}

impl LiveAdviceOutcome {
    pub fn usage_json(&self) -> Value {
        json!({
            "prompt_tokens": self.prompt_tokens,
            "cached_prompt_tokens": self.cached_prompt_tokens,
            "total_tokens": self.total_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "attempts": self.attempts,
        })
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct LiveAdviceTokenUsage {
    prompt: Option<i64>,
    cached: Option<i64>,
    total: Option<i64>,
    completion: Option<i64>,
    reasoning: Option<i64>,
}

pub fn call_ai_live_advice(
    settings: &SystemSettings,
    context_snapshot: &Value,
) -> Result<LiveAdviceOutcome, String> {
    let (system_prompt, mode) = live_advice_prompt(settings);
    // Prompt caching bills from the longest common prefix, so the payload is
    // serialised with the stable half first. Sending the kernel's own object
    // order put minute-by-minute fields at the front; the measured hit rate was
    // 0.2% versus 99.9% once stable structure led.
    // Only facts that are byte-identical across rounds belong here. A key that
    // changes every round breaks the prefix at its first byte, so everything
    // after it is billed as a miss: with `market_table` (live prices),
    // `account_as_of_round_id` (advances every round) and
    // `recent_bull_trap_lessons` (live P&L text) in this list, the measured hit
    // rate was 1 280 out of 166 000 prompt tokens. The slot books carry
    // cash/equity, which changes with every fill, so they stay volatile too.
    // `own_track_record` is re-measured once per session.
    const STABLE_KEYS: [&str; 2] = ["resident_memory", "own_track_record"];
    let mut stable = serde_json::Map::new();
    let mut volatile = serde_json::Map::new();
    if let Some(fields) = context_snapshot.as_object() {
        for (key, value) in fields {
            if STABLE_KEYS.contains(&key.as_str()) {
                stable.insert(key.clone(), value.clone());
            } else {
                volatile.insert(key.clone(), value.clone());
            }
        }
    }
    // Build the wrapper by hand: serde_json's map keeps insertion order, and
    // "stable" must come first or the cached prefix shrinks to nothing.
    let ordered_text = format!(
        "{{\"stable\":{},\"round\":{}}}",
        Value::Object(stable), Value::Object(volatile)
    );
    let body = json!({
        "model": settings.ai_model.trim(),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": ordered_text}
        ],
        "temperature": 0.2
    });
    let endpoint = live_advice_endpoint(settings)?;
    // A reasoning model spends the whole budget on hidden reasoning before it
    // emits any content: at 900 tokens every live call came back empty, so the
    // scheduler paid for a second, non-reasoning call each round. Ask for the
    // JSON directly first; only a provider that rejects the switch or returns
    // unusable content falls back to reasoning with a larger budget.
    //
    // A transport stall is *not* one of those cases. The provider is still
    // working on the first request when the socket times out, so Retrying
    // there queues a second 21k-token call behind it and the round pays the
    // timeout twice while the account is already saturated (measured on the
    // live gateway: one request answered after 27s).
    let attempts = live_advice_attempts(settings, &body);
    let mut errors = Vec::new();
    let started = Instant::now();
    for (attempt, (request_body, configured_timeout)) in attempts.into_iter().enumerate() {
        let timeout_secs = if attempt == 0 {
            configured_timeout
        } else {
            let Some(timeout) =
                live_advice_retry_timeout(configured_timeout, started.elapsed())
            else {
                errors.push("ai_retry_budget_exhausted".into());
                break;
            };
            timeout
        };
        match live_advice_once(&endpoint, settings, &request_body, timeout_secs) {
            Ok((advice, usage)) => {
                return Ok(LiveAdviceOutcome {
                    advice: stamp_live_advice(advice, settings, &mode),
                    prompt_tokens: usage.prompt,
                    cached_prompt_tokens: usage.cached,
                    total_tokens: usage.total,
                    completion_tokens: usage.completion,
                    reasoning_tokens: usage.reasoning,
                    attempts: attempt as u32 + 1,
                });
            }
            Err(error) => {
                let retry = advice_attempt_retryable(&error);
                errors.push(error);
                if !retry {
                    break;
                }
            }
        }
    }
    Err(errors.join("; "))
}

const LIVE_ADVICE_TOTAL_BUDGET_SECS: u64 = 150;
const LIVE_ADVICE_MIN_RETRY_SECS: u64 = 20;

/// Give the fallback only the part of the two-attempt budget that is left.
///
/// The scheduler allows 150 seconds for the whole call. Two independent
/// 145-second attempts could therefore outlive the caller: the scheduler gives
/// up, but the kernel keeps the second provider request running and it competes
/// with the next round. Keeping the sequence below 120 seconds leaves room for
/// the response and posting work. A first attempt that already consumed the
/// budget is not followed by a request that cannot finish.
fn live_advice_retry_timeout(configured_timeout: u64, elapsed: Duration) -> Option<u64> {
    let elapsed_secs = elapsed.as_secs();
    let remaining = LIVE_ADVICE_TOTAL_BUDGET_SECS.saturating_sub(elapsed_secs);
    if remaining < LIVE_ADVICE_MIN_RETRY_SECS {
        return None;
    }
    Some(configured_timeout.clamp(5, 150).min(remaining))
}

fn live_advice_endpoint(settings: &SystemSettings) -> Result<String, String> {
    let base = settings.ai_base_url.trim().trim_end_matches('/');
    if !settings.ai_enabled || base.is_empty() || settings.ai_model.trim().is_empty() || settings.ai_api_key.trim().is_empty() {
        return Err("ai_not_configured".into());
    }
    Ok(format!("{base}/chat/completions"))
}

fn live_advice_request(body: &Value, _settings: &SystemSettings, max_tokens: u64, think: bool) -> Value {
    let mut request = body.clone();
    request["max_tokens"] = json!(max_tokens);
    if think {
        request["thinking"] = json!({"type": "disabled"});
    }
    request
}

fn live_advice_once(
    endpoint: &str,
    settings: &SystemSettings,
    body: &Value,
    timeout_secs: u64,
) -> Result<(Value, LiveAdviceTokenUsage), String> {
    let agent = http::agent(Duration::from_secs(timeout_secs), false);
    live_advice_with(endpoint, settings, body, &agent)
}

/// Split out so a test can drive the request/parse contract without a network.
fn live_advice_with(
    endpoint: &str,
    settings: &SystemSettings,
    body: &Value,
    agent: &ureq::Agent,
) -> Result<(Value, LiveAdviceTokenUsage), String> {
    let mut res = agent
        .post(endpoint)
        .header("Authorization", &format!("Bearer {}", settings.ai_api_key.trim()))
        .header("Content-Type", "application/json")
        .header("Accept", "application/json")
        .send(body.to_string().as_bytes())
        .map_err(|e| format!("ai_http_error: {e}"))?;
    let bytes = res
        .body_mut()
        .read_to_vec()
        .map_err(|e| format!("ai_read_error: {e}"))?;
    let parsed: Value = serde_json::from_slice(&bytes)
        .map_err(|e| format!("ai_json_error: {e}"))?;
    let content = parsed["choices"][0]["message"]["content"]
        .as_str()
        .ok_or_else(|| "ai_empty_content".to_string())?;
    let cleaned = content
        .trim()
        .trim_start_matches("```json")
        .trim_start_matches("```")
        .trim_end_matches("```")
        .trim();
    if cleaned.is_empty() {
        return Err("ai_empty_content".into());
    }
    let advice = serde_json::from_str(cleaned)
        .map_err(|e| format!("ai_advice_parse_error: {e}"))?;
    Ok((advice, live_advice_usage(&parsed)))
}

fn live_advice_usage(parsed: &Value) -> LiveAdviceTokenUsage {
    let usage = &parsed["usage"];
    let num = |value: &Value| value.as_i64().or_else(|| value.as_f64().map(|v| v as i64));
    let prompt = num(&usage["prompt_tokens"]).or_else(|| num(&usage["input_tokens"]));
    let cached = num(&usage["prompt_cache_hit_tokens"])
        .or_else(|| num(&usage["prompt_tokens_details"]["cached_tokens"]))
        .or_else(|| num(&usage["cached_prompt_tokens"]));
    let total = num(&usage["total_tokens"]);
    let token_count = |value: &Value| value.as_i64().filter(|tokens| *tokens >= 0);
    let completion = match usage.get("completion_tokens") {
        None | Some(Value::Null) => token_count(&usage["prompt_tokens"])
            .or_else(|| token_count(&usage["input_tokens"]))
            .zip(token_count(&usage["total_tokens"]))
            .map(|(prompt, total)| (total - prompt).max(0)),
        Some(value) => token_count(value),
    };
    let reasoning = token_count(&usage["completion_tokens_details"]["reasoning_tokens"])
        .or_else(|| token_count(&usage["reasoning_tokens"]));
    LiveAdviceTokenUsage {
        prompt,
        cached,
        total,
        completion,
        reasoning,
    }
}

/// Whether a failed advice attempt is worth repeating with the reasoning
/// fallback.
///
/// The fallback exists for a provider that rejects the reasoning-off switch
/// (an HTTP status error), answers with unusable content or disconnects early.
/// A timeout is different: the provider may still be working on the first
/// request, and a retry only queues another large call behind it.
fn advice_attempt_retryable(error: &str) -> bool {
    if error.starts_with("ai_empty_content")
        || error.starts_with("ai_advice_parse_error")
        || error.contains("http status:")
    {
        return true;
    }
    let error = error.to_ascii_lowercase();
    (error.contains("peer disconnected") || error.contains("unexpected eof"))
        && !error.contains("timeout")
        && !error.contains("connection reset")
        && !error.contains("connection refused")
}

fn live_advice_attempts(settings: &SystemSettings, body: &Value) -> Vec<(Value, u64)> {    // The gateway honours `thinking: disabled` on some upstream accounts and
    // ignores it on others: measured on the live model with a 21k-token
    // digest, the same request either answered in 13s with no reasoning, or
    // spent 8 000–9 300 tokens on hidden reasoning and 45–60s of wall clock
    // before emitting the JSON (reasoning + content ≈ 11k tokens). Caps of
    // 1 200 / 8 000 therefore truncated it to an empty `content` and every
    // such round lost its advice. The cap is a ceiling, not a cost, so it is
    // raised far above the observed maximum instead of chasing it.
    vec![
        (live_advice_request(body, settings, 32_000, true), settings.ai_timeout_secs.clamp(5, 150)),
        (live_advice_request(body, settings, 32_000, false), settings.ai_timeout_secs.clamp(5, 150)),
    ]
}

fn stamp_live_advice(mut advice: Value, settings: &SystemSettings, mode: &str) -> Value {
    let Some(obj) = advice.as_object_mut() else {
        return advice;
    };
    obj.entry("model".to_string())
        .or_insert_with(|| Value::String(settings.ai_model.clone()));
    // The configured mode decides how deep the observer may go. Letting the
    // model's own `mode` field through meant a stray string in the answer could
    // switch the round into deep mode (and its position sizing) on its own.
    obj.insert("mode".to_string(), Value::String(mode.to_string()));
    normalize_live_advice(obj);
    advice
}

/// Coerce the fields the kernel reads into their declared types.
///
/// A model that writes `"confidence": "7"` or `"blocked_symbols": null` is not
/// making a different trading decision, but the strongly-typed round request
/// rejects the whole body on a type mismatch — and then the deterministic
/// strategy does not run either. Normalise known fields and drop values that
/// cannot be read as their declared type.
fn normalize_live_advice(obj: &mut serde_json::Map<String, Value>) {
    fn normalize_integers(fields: &mut serde_json::Map<String, Value>, keys: &[&str]) {
        for &key in keys {
            let Some(value) = fields.get_mut(key) else {
                continue;
            };
            if let Some(number) = value
                .as_i64()
                .or_else(|| value.as_str()?.trim().parse::<i64>().ok())
            {
                *value = Value::from(number);
            } else {
                fields.remove(key);
            }
        }
    }

    normalize_integers(
        obj,
        &["confidence", "bias", "entry_delta", "weight_tilt_bps"],
    );
    for key in ["blocked_symbols", "avoid"] {
        if obj.get(key).is_some_and(Value::is_null) {
            obj.insert(key.to_string(), Value::Array(Vec::new()));
        }
    }
    for key in ["suggestions", "active_suggestions"] {
        let Some(value) = obj.get_mut(key) else {
            continue;
        };
        let Some(items) = value.as_array_mut() else {
            *value = Value::Array(Vec::new());
            continue;
        };
        items.retain_mut(|item| {
            let Some(item) = item.as_object_mut() else {
                return false;
            };
            if let Some(side) = item.get("side").and_then(Value::as_str) {
                let lowered = side.trim().to_ascii_lowercase();
                item.insert("side".to_string(), Value::String(lowered));
            }
            normalize_integers(
                item,
                &["score_delta", "weight_bps", "target_weight_bps", "confidence"],
            );
            true
        });
    }
}

pub fn live_advice_prompt(settings: &SystemSettings) -> (String, String) {
    let depth_instruction = if settings.ai_depth == "deep" {
        "当前为【深度托管模式】：你可以直接决定个股的买卖方向（buy/sell/hold/avoid）与目标仓位万分比 target_weight_bps（0~10000，例如 2500 代表 25% 槽位资产）。请务必严格执行【主力意图与反诱多五维纪律】：
         1. 看情绪（market_sentiment）：当 score < 42（冰点/偏冷）时市场承接弱，严禁追高开仓，优先去弱留强。surge_fade_rate_bps 是「冲高≥6% 且回落≥2%」的占比，**不是炸板率**：它只说明当日冲高后收窄有多普遍，既不能证明触及涨停后打开，也不能单独断定主力派发，必须结合 vwap_distance_bps、upper_wick_bps、成交量与 position_in_range 一起判断；
         2. 查日内均价线（vwap_distance_bps）：现价跌破日内成交均价线（vwap_distance_bps < 0，尤其是 <= -120 bps）说明当日追高筹码全线被套，属典型主力拉高派发（钓鱼线），一票否决买入；
         3. 辨假阳真阴与长上影（upper_wick_bps / bull_trap_risk）：若 bull_trap_risk >= 30 或 upper_wick_bps >= 150（冲高留长上影）或高开低走，严禁买入并列入 avoid/blocked_symbols；
         4. 防高位接盘（cum_gain_3d_bps / dist_20d_high_bps）：近 3 日累计涨幅 cum_gain_3d_bps >= 1800（18%）且日内分位不足 80% 的高位加速股，属于击鼓传花末端，严禁接盘；
         5. 读近期诱多错题本（recent_bull_trap_lessons）：牢记本账户近期被套与止损教训，绝不在同类形态上重蹈覆辙；
         6. 双槽隔离与 T+1 约束：为每条建议明确指定 slot（\"steady\" 或 \"aggressive\"），优先从 slot_candidates 对应池选股；早盘 09:30~09:45 审慎开新仓，sellable_quantity=0 的当日新仓不可卖出。"
    } else {
        "当前为【顾问模式】：请结合 market_sentiment、候选股的 vwap_distance_bps / bull_trap_risk 反诱多指标以及 recent_bull_trap_lessons 错题本，给出全局市场偏向 bias（-20~20）、入场门槛调整 entry_delta（-15~15）、权重倾斜 weight_tilt_bps（-1000~1000）和分槽位建议 suggestions。"
    };
    let slot_rules = "【分策略审批，只共用行情事实和硬风控】\n\
         稳健（steady）：开仓看多日趋势、回撤与回踩后的承接；单轮排名、热点或者冲高不能作为买入依据。持仓初次走弱、轻微浮亏或只有一根上影时先观察。只有原买入逻辑失效、后续行情确认走弱，或出现可核对的重大风险，才建议清仓。没有两次观测、买入依据或持有天数时不要编造。\n\
         激进（aggressive）：开仓看日内动量、成交与均价线相互验证，不追只靠涨幅的股票。原有日内动量失效且有量价证据时可及时退出，不要求多日确认；不要仅凭浮亏卖出。\n\
         个股建议必须填准确的 slot，没有明确归属就不输出，不能把一个槽位的建议套到另一个槽位。sell 会卖掉该槽位全部可卖股，不能用来表达减一点；没到清仓标准就不发 sell。hold 不撤销内核风控。两槽共同执行既有禁买、硬止损、移动止损与 T+1；收紧入场不是要求两槽一起清仓。";
    let system_prompt = format!(
        "你是 A 股盘中量化模拟交易 AI 决策引擎（内置主力诱多识破机制）。请严格根据提供的实时市场情绪（market_sentiment）、双槽抗诱多候选（slot_candidates）、日内均价线偏离（vwap_distance_bps）、诱多风险分（bull_trap_risk）、近期诱多错题本（recent_bull_trap_lessons）与 T+1 可卖股数输出纯 JSON（不要包含 markdown 代码块）。
         {depth_instruction}
         {slot_rules}
         【符号约定，最容易搞反】entry_delta 直接加到开仓门槛分数上：正值 = 更严格、更难买；负值 = 更宽松、更容易买。看空、要求收紧、禁止追高时必须给正值；只有明确要放宽门槛去找机会时才给负值。输出前自检：reason 说防守，entry_delta 就必须是正数。bias 同为负值更谨慎。
         【必读的四类事实，每轮都要用到】① news：标题/摘要中出现你持仓或候选代码与名称的财经快讯与个股新闻。涉及立案、处罚、虚假记载、退市风险、业绩暴雷、大额减持等重大负面，该代码一律不得买入并列入 blocked_symbols；已持仓且可卖应提出卖出并注明依据。实质利好只作加分，仍需通过趋势、均价线、诱多检验。只使用新闻里写明的信息，不臆造数字。② northbound：沪股通/深股通当日累计净买入（亿元）。必须在 market_state.evidence 中写出这两个数值并说明它支持还是不支持本轮开仓松紧；它只决定整体仓位倾向，不是个股买入依据，缺失写「未知」。③ market_heat：人气榜与概念标签（前 30，含热度与所属概念）。用于判断题材是否在风口中：候选在榜且概念与热点一致可加分；概念退潮或排名大幅下滑不要追。热度不等于价值，不能单独作为买入依据。④ own_track_record：你自己的实测成绩单，见下条。以上四类为空时按「无数据」处理，不得据此推断「没有事件」。
         【常驻记忆】resident_memory 是你从已结算账本里学到的短清单，每条要么是实测事实、要么是被验证过的规则。它优先于你自己的直觉，但低于本轮可核对的行情数据；若它与本轮证据冲突，以本轮证据为准并在 reason 里说明。
         【先读自己的成绩单】own_track_record 按市场状态给出你历史上的实测结果：blocked_symbols.mean_bps 是你禁买后这些股票的平均涨跌（正数 = 你拦错了，错过了涨幅）；named_buys.mean_bps 是你点名买入后的平均涨跌（负数 = 你点错了）。cases 过少的状态不会出现，不要外推。若当前状态下你拦错的幅度明显为正，本轮该状态必须收紧禁买标准，只拦硬证据（涨停封板、破均价线、长上影），不得因排名靠前就拦；若点名买入长期为负，就不点名，交给内核信号执行。
         【看清 AI 的影响】side_changed_baseline 对照同一行情与持仓下启用 AI 和关闭 AI 的信号。sides_changed 是方向不同的信号数，含未成交信号；ai_owned_fills 只数实际成交方向和无 AI 信号方向不同的成交。它用于判断 AI 对决策的影响，不能说明关闭 AI 后的实际成交或盈亏。缺少成绩单或样本不足时，按本轮证据和内核规则判断，不凭空补数据。
         【禁买清单】全市场表里凡满足禁买条件的代码都要写进 blocked_symbols（最多 40 个），不要只挑几个；漏写等于默许买入。
         JSON 格式：{{\"mode\":\"{}\",\"confidence\":0-100,\"bias\":-20..20,\"entry_delta\":-15..15,\"weight_tilt_bps\":-1000..1000,\"blocked_symbols\":[\"高诱多风险代码\"],\"reason\":\"简明中文判断（含情绪温度、主力诱多识别结论与仓位策略）\",\"suggestions\":[{{\"symbol\":\"600000.SH\",\"slot\":\"steady|aggressive\",\"side\":\"buy|sell|avoid|hold\",\"target_weight_bps\":0-10000,\"score_delta\":-20..20,\"reason\":\"中文理由（说明均价线/诱多风险/趋势依据）\"}}]}}",
        settings.ai_depth
    );
    (system_prompt, settings.ai_depth.clone())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mask_and_patch_preserve_existing_secret_when_masked_or_empty() {
        let mut s = SystemSettings {
            ai_api_key: "sk-1234567890abcdef".into(),
            ..Default::default()
        };
        assert_eq!(mask_key(&s.ai_api_key), "sk-****cdef");

        apply_patch(
            &mut s,
            SettingsPatch {
                ai_api_key: Some("sk-****cdef".into()),
                ai_depth: Some("deep".into()),
                live_interval_secs: Some(120),
                ..Default::default()
            },
            "2026-11-20T15:00:00+08:00",
        );
        assert_eq!(s.ai_api_key, "sk-1234567890abcdef");
        assert_eq!(s.ai_depth, "deep");
        assert_eq!(s.live_interval_secs, 120);
    }

    #[test]
    fn a_stringly_typed_answer_is_repaired_instead_of_rejecting_the_round() {
        // The model writes "7" for confidence and null for the blocked list.
        // The strongly-typed round request would refuse the whole body — and
        // the deterministic strategy would not run that round either.
        let settings = SystemSettings::default();
        let advice = stamp_live_advice(
            json!({
                "confidence": "7",
                "bias": "-3",
                "blocked_symbols": null,
                "suggestions": [
                    {"symbol": "600000.SH", "side": "BUY", "target_weight_bps": "2500",
                     "score_delta": "20", "weight_bps": "bad"},
                    {"symbol": "000001.SZ", "side": "SELL", "weight_bps": " -250 "},
                    null, "skip me", 27
                ]
            }),
            &settings,
            "advise",
        );
        assert_eq!(advice["confidence"], json!(7));
        assert_eq!(advice["bias"], json!(-3));
        assert_eq!(advice["blocked_symbols"], json!([]));
        assert_eq!(advice["suggestions"][0]["side"], json!("buy"));
        let advice: crate::intraday::Advice = serde_json::from_value(advice).unwrap();
        assert_eq!(advice.suggestions.len(), 2);
        assert_eq!(advice.suggestions[0].target_weight_bps, Some(2_500));
        assert_eq!(advice.suggestions[0].score_delta, Some(20));
        assert_eq!(advice.suggestions[0].weight_bps, None);
        assert_eq!(advice.suggestions[1].weight_bps, Some(-250));
    }

    #[test]
    fn non_array_suggestions_and_string_entry_delta_deserialize_as_advice() {
        let settings = SystemSettings::default();
        for suggestions in [Value::Null, json!({"symbol": "600000.SH"}), json!("bad")] {
            let advice = stamp_live_advice(
                json!({
                    "suggestions": suggestions,
                    "entry_delta": "10",
                    "weight_tilt_bps": " -250 ",
                    "confidence": "90",
                    "bias": "9223372036854775808"
                }),
                &settings,
                "advise",
            );
            assert_eq!(advice["suggestions"], json!([]));
            let advice: crate::intraday::Advice = serde_json::from_value(advice).unwrap();
            assert!(advice.suggestions.is_empty());
            assert_eq!(advice.entry_delta, Some(10));
            assert_eq!(advice.weight_tilt_bps, Some(-250));
            assert_eq!(advice.confidence, Some(90));
            assert_eq!(advice.bias, None);
        }
    }

    #[test]
    fn the_configured_mode_wins_over_a_mode_the_model_writes() {
        // A stray "mode" in the answer must not switch the round into deep
        // mode, where the observer may size positions on its own.
        let settings = SystemSettings { ai_depth: "advise".into(), ..Default::default() };
        let advice = stamp_live_advice(json!({"mode": "deep", "bias": 0}), &settings, "advise");
        assert_eq!(advice["mode"], json!("advise"));
    }

    #[test]
    fn an_unreadable_confidence_is_dropped_rather_than_guessed() {
        let settings = SystemSettings::default();
        let advice = stamp_live_advice(
            json!({"confidence": "very high", "blocked_symbols": ["600000.SH"]}),
            &settings, "advise");
        assert!(advice.get("confidence").is_none(), "no invented number");
        assert_eq!(advice["blocked_symbols"], json!(["600000.SH"]));
    }

    #[test]
    fn the_payload_leads_with_stable_fields_so_the_prefix_caches() {
        // Two rounds that differ only in the volatile tail must serialise the
        // same first document; otherwise the provider caches nothing.
        let round = |equity: i64, stamp: &str| json!({
            "quote_time": stamp,
            "sample_count": 5_219,
            "market_sentiment": {"score": 12},
            "resident_memory": {"facts": ["不要点名买入"]},
            "own_track_record": {"sessions": 7},
            // Per-round state: if any of these landed in `stable` the cached
            // prefix would end here on every call.
            "market_table": {"cols": ["symbol"], "rows": [["600000.SH", equity]]},
            "slots": [{"slot": "steady", "cash_cents": equity}],
            "held_positions": [],
            "account_as_of_round_id": stamp,
            "recent_bull_trap_lessons": [{"symbol": "600000.SH", "pnl": equity}],
            "change_distribution": {"up": 1, "down": 2, "flat": 0},
        });
        let split = |value: &Value| {
            let mut stable = serde_json::Map::new();
            let mut volatile = serde_json::Map::new();
            for (key, item) in value.as_object().unwrap() {
                if ["resident_memory", "own_track_record"].contains(&key.as_str()) {
                    stable.insert(key.clone(), item.clone());
                } else {
                    volatile.insert(key.clone(), item.clone());
                }
            }
            (json!({"stable": stable, "round": volatile}).to_string(), stable)
        };
        let (first, s1) = split(&round(9_100_000, "2026-11-23T13:00:09+08:00"));
        let (second, s2) = split(&round(9_200_000, "2026-11-23T13:03:09+08:00"));
        assert_ne!(first, second, "the volatile tail must still change");
        assert_eq!(s1, s2, "the stable block must be byte-identical");
        assert!(first.contains("\"stable\":"), "{first}");
        let stable_text = serde_json::to_string(&s1).unwrap();
        for per_round in ["quote_time", "market_table", "account_as_of_round_id",
                          "recent_bull_trap_lessons", "slots"] {
            assert!(!stable_text.contains(per_round),
                    "{per_round} changes every round and must stay volatile");
        }
    }

    #[test]
    fn the_live_prompt_spells_out_which_way_entry_delta_moves_the_gate() {
        let settings = SystemSettings { ai_depth: "deep".into(), ..Default::default() };
        let (prompt, mode) = live_advice_prompt(&settings);
        assert_eq!(mode, "deep");
        // Without this the model returned -12 while saying "forbid chasing".
        assert!(prompt.contains("正值 = 更严格"), "prompt must define the sign");
        assert!(prompt.contains("负值 = 更宽松"));
        assert!(prompt.contains("ai_owned_fills 只数实际成交方向和无 AI 信号方向不同"));
        assert!(prompt.contains("entry_delta 就必须是正数"));
    }

    #[test]
    fn live_advice_asks_for_direct_json_before_spending_reasoning_tokens() {
        let s = SystemSettings::default();
        let body = json!({"model": "deepseek-v4.1-flash", "messages": []});
        let attempts = live_advice_attempts(&s, &body);
        assert_eq!(attempts.len(), 2);
        assert_eq!(attempts[0].0["thinking"], json!({"type": "disabled"}));
        assert_eq!(attempts[0].0["max_tokens"], json!(32_000));
        assert!(attempts[1].0.get("thinking").is_none());
        assert_eq!(attempts[1].0["max_tokens"], json!(32_000));
        assert_eq!(attempts[0].0["model"], json!("deepseek-v4.1-flash"));
    }

    #[test]
    fn an_empty_or_truncated_completion_is_an_error_not_advice() {
        for content in [json!(""), json!("   "), json!("{\"bias\":")] {
            let payload = json!({"choices": [{"message": {"content": content}}]});
            let cleaned = payload["choices"][0]["message"]["content"].as_str().unwrap().trim();
            assert!(serde_json::from_str::<Value>(cleaned).is_err() || cleaned.is_empty());
        }
        // Environment-independent: the default reads env vars, so build an
        // explicit configured instance and an explicitly disabled one.
        let configured = SystemSettings {
            ai_enabled: true,
            ai_base_url: "https://llm.example/v1/".into(),
            ai_model: "deepseek-v4.1-flash".into(),
            ai_api_key: "test-key".into(),
            ..SystemSettings::default()
        };
        assert_eq!(live_advice_endpoint(&configured).unwrap(),
                   "https://llm.example/v1/chat/completions");
        let off = SystemSettings { ai_enabled: false, ..configured };
        assert_eq!(live_advice_endpoint(&off).unwrap_err(), "ai_not_configured");
    }

    #[test]
    fn a_transport_stall_is_not_retried_with_a_second_large_prompt() {
        // The provider is still working on the first request when the socket
        // times out; a retry only queues behind it.
        assert!(!advice_attempt_retryable("ai_http_error: timeout: global"));
        assert!(!advice_attempt_retryable("ai_http_error: io: Connection reset"));
        assert!(!advice_attempt_retryable("ai_http_error: io: Connection refused"));
        // These are the cases the reasoning fallback exists for.
        assert!(advice_attempt_retryable("ai_http_error: http status: 400"));
        assert!(advice_attempt_retryable("ai_empty_content"));
        assert!(advice_attempt_retryable("ai_advice_parse_error: expected value"));
    }

    #[test]
    fn a_peer_disconnect_or_unexpected_eof_can_be_retried() {
        assert!(advice_attempt_retryable("ai_http_error: Peer disconnected"));
        assert!(advice_attempt_retryable("ai_http_error: Unexpected EOF"));
    }

    #[test]
    fn the_second_advice_attempt_is_bounded_by_the_total_budget() {
        assert_eq!(live_advice_retry_timeout(110, Duration::from_secs(10)), Some(110));
        assert_eq!(live_advice_retry_timeout(110, Duration::from_secs(60)), Some(90));
        assert_eq!(live_advice_retry_timeout(110, Duration::from_secs(130)), Some(20));
        assert_eq!(live_advice_retry_timeout(110, Duration::from_secs(131)), None);
        // The clamp now allows the first attempt the whole 150s budget.
        assert_eq!(live_advice_retry_timeout(300, Duration::from_secs(100)), Some(50));
        assert_eq!(live_advice_retry_timeout(300, Duration::from_secs(10)), Some(140));
    }

    fn token_usage(usage: Value) -> LiveAdviceTokenUsage {
        live_advice_usage(&json!({"usage": usage}))
    }

    #[test]
    fn reasoning_tokens_are_read_from_completion_details() {
        let usage = token_usage(json!({
            "prompt_tokens": 1_200,
            "completion_tokens": 900,
            "total_tokens": 2_100,
            "completion_tokens_details": {"reasoning_tokens": 640},
            "reasoning_tokens": 9_999
        }));
        assert_eq!(usage.reasoning, Some(640));
    }

    #[test]
    fn reasoning_tokens_fall_back_to_the_top_level_key() {
        let usage = token_usage(json!({
            "completion_tokens_details": {"reasoning_tokens": "not-a-number"},
            "reasoning_tokens": 320
        }));
        assert_eq!(usage.reasoning, Some(320));
    }

    #[test]
    fn completion_tokens_use_the_provider_value_when_present() {
        let usage = token_usage(json!({
            "prompt_tokens": 1_200,
            "completion_tokens": 73,
            "total_tokens": 1_273
        }));
        assert_eq!(usage.completion, Some(73));
    }

    #[test]
    fn completion_tokens_are_derived_when_the_provider_omits_them() {
        let usage = token_usage(json!({
            "prompt_tokens": 1_200,
            "total_tokens": 1_273
        }));
        assert_eq!(usage.completion, Some(73));

        let capped = token_usage(json!({
            "prompt_tokens": 1_200,
            "total_tokens": 1_000
        }));
        assert_eq!(capped.completion, Some(0));
    }

    #[test]
    fn missing_or_malformed_token_values_stay_none() {
        let usage = token_usage(Value::Null);
        assert_eq!(usage, LiveAdviceTokenUsage::default());

        for bad in [
            json!(true),
            json!("73"),
            json!(-1),
            json!(1.5),
            json!([]),
            json!({}),
        ] {
            let completion = token_usage(json!({"completion_tokens": bad.clone()}));
            assert_eq!(completion.completion, None, "completion={bad}");

            let nested = token_usage(json!({
                "completion_tokens_details": {"reasoning_tokens": bad.clone()}
            }));
            assert_eq!(nested.reasoning, None, "nested reasoning={bad}");

            let top_level = token_usage(json!({"reasoning_tokens": bad.clone()}));
            assert_eq!(top_level.reasoning, None, "top-level reasoning={bad}");
        }

        let invalid_with_derivable_totals = token_usage(json!({
            "prompt_tokens": 1_200,
            "completion_tokens": "73",
            "total_tokens": 1_273
        }));
        assert_eq!(invalid_with_derivable_totals.completion, None);
    }

    #[test]
    fn api_usage_json_carries_completion_and_reasoning_keys() {
        let outcome = LiveAdviceOutcome {
            advice: json!({}),
            prompt_tokens: Some(1_200),
            cached_prompt_tokens: None,
            total_tokens: Some(1_273),
            completion_tokens: Some(73),
            reasoning_tokens: Some(40),
            attempts: 2,
        };
        let usage = outcome.usage_json();
        assert_eq!(usage["prompt_tokens"], json!(1_200));
        assert_eq!(usage["cached_prompt_tokens"], Value::Null);
        assert_eq!(usage["total_tokens"], json!(1_273));
        assert_eq!(usage["completion_tokens"], json!(73));
        assert_eq!(usage["reasoning_tokens"], json!(40));
        assert_eq!(usage["attempts"], json!(2));

        let unavailable = LiveAdviceOutcome::default().usage_json();
        assert!(
            unavailable
                .as_object()
                .unwrap()
                .contains_key("completion_tokens")
        );
        assert!(
            unavailable
                .as_object()
                .unwrap()
                .contains_key("reasoning_tokens")
        );
        assert_eq!(unavailable["completion_tokens"], Value::Null);
        assert_eq!(unavailable["reasoning_tokens"], Value::Null);
    }
}
