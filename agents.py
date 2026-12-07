"""
agents: chọn engine (Claude / Gemini qua Antigravity CLI `agy`) + mô hình cho từng bước, và nhiều tài khoản Google
cho agy (mỗi tài khoản một hạn mức riêng).

Cấu hình (config.json, khoá "autofix", trang theo dõi ghi):
    "agent_steps":     {"fix": {"engine": "claude", "model": "", "fallback": true}, "retest": {...}, "qa": {...}}
    "gemini_accounts": [{"name": "Tài khoản 2", "home": "~/.config/op-watch/agy-homes/tai-khoan-2"}]
    "gemini_default_account": true   # tài khoản agy đăng nhập sẵn trên máy (keyring) — false = không dùng

Tài khoản thêm vào chạy agy với HOME riêng + DBUS hỏng → agy không dùng keyring, lưu token vào file trong HOME đó, nên
các tài khoản tách hẳn nhau. Tài khoản mặc định chạy với môi trường bình thường.

fallback: engine của bước hết hạn mức / không có gói (tài khoản) dùng được → tự chạy bằng engine còn lại.
"""
import calendar
import json
import os
import re
import subprocess
import time

STEPS = (("fix", "Sửa code"), ("retest", "Test lại bản sửa (trước khi push)"), ("qa", "QA trên server test"))
ENGINES = ("claude", "gemini")
# Mức suy luận của Claude (claude --effort); "" = mặc định của CLI. Gemini: mức nằm trong tên mô hình (-low…-xhigh).
CLAUDE_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
CLAUDE_MODELS = (("", "Mặc định của gói"), ("opus", "Opus (mới nhất)"), ("sonnet", "Sonnet (mới nhất)"),
                 ("haiku", "Haiku (mới nhất)"), ("claude-fable-5-2", "Claude Fable 5.2"),
                 ("claude-opus-5-5", "Claude Opus 5.5"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
                 ("claude-haiku-5-5", "Claude Haiku 5.5"))
DEFAULT_NAME = "Tài khoản máy (mặc định)"
HOMES_DIR = os.path.expanduser("~/.config/op-watch/agy-homes")
# Dùng quá mức này của cửa sổ 5 giờ / 7 ngày thì coi tài khoản đã hết, chọn tài khoản khác.
FULL_AT = 0.97
USAGE_TTL = 900          # hạn mức cũ hơn (giây) thì hỏi lại trước khi chọn tài khoản
# Dấu "chưa đăng nhập" cũ hơn mức này thì hỏi lại (agy báo cần đăng nhập cả khi mất mạng / DNS lỗi lúc làm mới token —
# 07/12 12:40 SOAR-3215: một lần lỗi mạng làm mọi lượt QA sau đó bị chặn).
RELOGIN_CHECK = 300
MODELS_TTL = 86400
QUOTA_RX = re.compile(r"quota|rate.?limit|RESOURCE_EXHAUSTED|Too Many Requests|exhausted|usage limit", re.I)
AUTH_RX = re.compile(r"Authentication required|not logged in|not signed in|UNAUTHENTICATED|login required|"
                     r"invalid_grant|token (has been )?(expired|revoked)", re.I)


# ---- bước + engine ---------------------------------------------------------------------------------------------------
def steps(acfg, dcfg=None):
    """{bước: {engine, model, fallback}} — cấu hình đã lưu, thiếu thì theo khoá cũ (model, gemini_*, qa_*)."""
    dcfg = dcfg or {}
    gem = bool(acfg.get("gemini_enabled"))
    base = {
        "fix": {"engine": "claude", "model": acfg.get("model") or "", "effort": acfg.get("effort") or "",
                "fallback": True},
        "retest": {"engine": "gemini" if gem else "claude",
                   "model": (acfg.get("gemini_model") or "") if gem else "", "effort": "", "fallback": True},
        "qa": {"engine": dcfg.get("qa_engine") or "gemini",
               "model": dcfg.get("qa_model") or "", "effort": "", "fallback": True},
    }
    saved = acfg.get("agent_steps") or {}
    out = {}
    for key, _ in STEPS:
        s = dict(base[key])
        s.update({k: v for k, v in (saved.get(key) or {}).items() if k in ("engine", "model", "effort", "fallback")})
        if s["engine"] not in ENGINES:
            s["engine"] = base[key]["engine"]
        s["model"] = str(s.get("model") or "")
        s["effort"] = s.get("effort") if s.get("effort") in CLAUDE_EFFORTS else ""
        s["fallback"] = bool(s.get("fallback", True))
        out[key] = s
    return out


def step(acfg, key, dcfg=None):
    return steps(acfg, dcfg)[key]


def effort_for(acfg, key, engine, dcfg=None):
    """--effort cho Claude ở bước này ("" = mặc định). Chỉ khi engine chính của bước là Claude."""
    s = step(acfg, key, dcfg)
    return s["effort"] if engine == "claude" and s["engine"] == "claude" else ""


def other(engine):
    return "gemini" if engine == "claude" else "claude"


def model_for(acfg, key, engine, dcfg=None):
    """Mô hình dùng cho bước khi chạy bằng `engine` (engine dự phòng thì lấy mô hình mặc định của engine đó)."""
    s = step(acfg, key, dcfg)
    if s["engine"] == engine and s["model"]:
        return s["model"]
    if engine == "gemini":
        return (dcfg or {}).get("qa_model") if key == "qa" and (dcfg or {}).get("qa_model") else \
            (acfg.get("gemini_model") or "")
    return acfg.get("model") or ""


def validate_steps(data):
    """Kiểm tra dữ liệu trang gửi lên, trả bản đã làm sạch."""
    out = {}
    keys = dict(STEPS)
    for key, s in (data or {}).items():
        if key not in keys or not isinstance(s, dict):
            raise ValueError("bước không hợp lệ: %s" % key)
        engine = s.get("engine")
        if engine not in ENGINES:
            raise ValueError("engine không hợp lệ ở bước %s" % keys[key])
        model = str(s.get("model") or "").strip()
        if model and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]]{0,80}$", model):
            raise ValueError("tên mô hình không hợp lệ: %s" % model)
        effort = str(s.get("effort") or "")
        if effort not in CLAUDE_EFFORTS:
            raise ValueError("mức suy luận không hợp lệ: %s" % effort)
        out[key] = {"engine": engine, "model": model, "effort": effort if engine == "claude" else "",
                    "fallback": bool(s.get("fallback", True))}
    return out


# ---- tài khoản agy ---------------------------------------------------------------------------------------------------
def slug(name):
    import unicodedata
    s = unicodedata.normalize("NFKD", name.replace("đ", "d").replace("Đ", "D"))
    s = re.sub(r"[^a-z0-9]+", "-", s.encode("ascii", "ignore").decode().lower()).strip("-")
    return s[:40] or "tai-khoan"


def accounts(acfg):
    """[{name, slug, home}] — home None = tài khoản mặc định của máy."""
    out = []
    if acfg.get("gemini_default_account", True):
        out.append({"name": DEFAULT_NAME, "slug": "default", "home": None})
    for a in acfg.get("gemini_accounts") or []:
        if a.get("name") and a.get("home"):
            out.append({"name": a["name"], "slug": slug(a["name"]), "home": os.path.expanduser(a["home"]),
                        "email": a.get("email") or ""})
    return out


def account_env(acct, base=None):
    """Môi trường chạy agy cho tài khoản (None = giữ môi trường hiện tại)."""
    if not acct or not acct.get("home"):
        return None if base is None else dict(base)
    env = dict(base if base is not None else os.environ)
    env["HOME"] = acct["home"]
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"  # không dùng keyring → token lưu file trong HOME
    for k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env.pop(k, None)
    return env


def agy(acfg):
    return os.path.expanduser(acfg.get("gemini_cmd") or "~/.local/bin/agy")


def _usage_path(root, acct):
    # Tài khoản mặc định giữ tên file cũ (gemini.json) để trang / công cụ cũ vẫn đọc được.
    name = "gemini.json" if acct["slug"] == "default" else "gemini-%s.json" % acct["slug"]
    return os.path.join(root, ".usage", name)


def parse_usage(stdout):
    groups = json.loads(stdout)["command"]["data"]["groups"]
    out = []
    for g in groups:
        item = {"name": g.get("name"), "desc": g.get("description", "")}
        for b in g.get("buckets", []):
            key = "five_hour" if b.get("window") == "5h" else "seven_day" if b.get("window") == "weekly" else None
            if not key:
                continue
            reset = b.get("reset_time")
            try:
                reset_ts = calendar.timegm(time.strptime(reset, "%Y-%m-%dT%H:%M:%SZ")) if reset else None
            except ValueError:
                reset_ts = None
            item[key] = {"used": round(1 - float(b.get("remaining_fraction", 1)), 4), "resetsAt": reset_ts}
        out.append(item)
    return out


def probe(acfg, root, acct, timeout=90):
    """Hỏi hạn mức (agy /usage, không tốn token). Ghi + trả {at, groups, error, login}."""
    data = {"at": time.time(), "groups": [], "error": "", "login": True}
    os.makedirs(acct["home"], exist_ok=True) if acct.get("home") else None
    try:
        res = subprocess.run([agy(acfg), "-p", "/usage", "--output-format", "json"], cwd=root,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                             universal_newlines=True, errors="replace", timeout=timeout, env=account_env(acct))
        text = (res.stdout or "") + "\n" + (res.stderr or "")
        if AUTH_RX.search(text):
            data.update(login=False, error="chưa đăng nhập")
        else:
            data["groups"] = parse_usage(res.stdout)
    except Exception as ex:  # noqa: BLE001
        data["error"] = "không đọc được hạn mức: %s" % str(ex)[:150]
    os.makedirs(os.path.join(root, ".usage"), exist_ok=True)
    with open(_usage_path(root, acct), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    if data["groups"]:
        clear_exhausted(root, acct)
    return data


def load_usage(root, acct):
    try:
        with open(_usage_path(root, acct), encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("error", "")
        d.setdefault("login", True)
        return d
    except (OSError, ValueError):
        return {"at": 0, "groups": [], "error": "", "login": True}


def group_name(model):
    """Nhóm hạn mức của mô hình trong /usage của agy."""
    return "claude" if re.match(r"(claude|gpt)", model or "", re.I) else "gemini"


def group_used(usage, model):
    """Mức dùng cao nhất (5 giờ / 7 ngày) của nhóm hạn mức chứa mô hình; None = chưa biết."""
    want = group_name(model)
    for g in usage.get("groups") or []:
        if want in (g.get("name") or "").lower():
            vals = [g[k]["used"] for k in ("five_hour", "seven_day") if g.get(k)]
            return max(vals) if vals else None
    return None


def group_reset(usage, model):
    want = group_name(model)
    for g in usage.get("groups") or []:
        if want in (g.get("name") or "").lower():
            ts = [g[k]["resetsAt"] for k in ("five_hour", "seven_day")
                  if g.get(k) and g[k].get("resetsAt") and g[k]["used"] >= FULL_AT]
            return min(ts) if ts else None
    return None


# Tài khoản vừa báo hết hạn mức khi chạy: <root>/.gemini-exhausted.json {slug: {at, until, reason, group}}
def _ex_path(root):
    return os.path.join(root, ".gemini-exhausted.json")


def exhausted(root):
    try:
        with open(_ex_path(root), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {k: v for k, v in data.items() if (v.get("until") or 0) > now}


def mark_exhausted(root, acct, reason, model=""):
    data = exhausted(root)
    until = group_reset(load_usage(root, acct), model) or time.time() + 3600
    data["%s:%s" % (acct["slug"], group_name(model))] = {"at": time.time(), "until": until, "reason": reason[:200]}
    with open(_ex_path(root), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def clear_exhausted(root, acct):
    data = exhausted(root)
    left = {k: v for k, v in data.items() if not k.startswith(acct["slug"] + ":")}
    if left != data:
        with open(_ex_path(root), "w", encoding="utf-8") as f:
            json.dump(left, f, ensure_ascii=False)


def account_block(acfg, root, acct, model, fresh=True):
    """Lý do không dùng được tài khoản cho mô hình này ("" = dùng được)."""
    ex = exhausted(root).get("%s:%s" % (acct["slug"], group_name(model)))
    if ex:
        return "%s hết hạn mức tới %s" % (acct["name"], time.strftime("%d/%m %H:%M", time.localtime(ex["until"])))
    usage = load_usage(root, acct)
    age = time.time() - (usage.get("at") or 0)
    if (fresh and age > USAGE_TTL) or (not usage.get("login", True) and age > RELOGIN_CHECK):
        usage = probe(acfg, root, acct, timeout=60)
    if not usage.get("login", True):
        return "%s chưa đăng nhập" % acct["name"]
    used = group_used(usage, model)
    if used is not None and used >= FULL_AT:
        return "%s đã dùng %d%% hạn mức %s" % (acct["name"], round(used * 100), group_name(model).title())
    return ""


def pick_account(acfg, root, model, exclude=(), fresh=True):
    """Tài khoản agy còn hạn mức nhiều nhất cho mô hình. Trả (tài khoản, lý do) — None khi không còn tài khoản."""
    cands, reasons = [], []
    for acct in accounts(acfg):
        if acct["slug"] in exclude:
            continue
        why = account_block(acfg, root, acct, model, fresh=fresh)
        if why:
            reasons.append(why)
            continue
        used = group_used(load_usage(root, acct), model)
        cands.append((used if used is not None else 0.5, acct))
    if not cands:
        return None, "; ".join(reasons) or "chưa có tài khoản Gemini"
    cands.sort(key=lambda x: x[0])
    return cands[0][1], ""


def gemini_available(acfg, root, model, fresh=False):
    return bool(acfg.get("gemini_enabled")) and pick_account(acfg, root, model, fresh=fresh)[0] is not None


def run_agy(acfg, root, model, runner, label="Gemini"):
    """
    Chạy agy bằng tài khoản còn hạn mức; tài khoản báo hết hạn mức / chưa đăng nhập thì đánh dấu và chạy lại bằng
    tài khoản khác. runner(env) → (văn bản để soi lỗi, kết quả). Trả (kết quả, tài khoản, lý do dừng).
    Lý do dừng "" = đã chạy xong bằng một tài khoản (kết quả của agy, có thể vẫn là lỗi khác).
    """
    tried, result, acct = [], None, None
    while True:
        nxt, why = pick_account(acfg, root, model, exclude=tried)
        if nxt is None:
            return result, acct, why
        acct = nxt
        tried.append(acct["slug"])
        text, result = runner(account_env(acct))
        if AUTH_RX.search(text or ""):
            data = load_usage(root, acct)
            data.update(login=False, error="chưa đăng nhập", at=time.time())
            os.makedirs(os.path.join(root, ".usage"), exist_ok=True)
            with open(_usage_path(root, acct), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            continue
        if quota_hit(text):
            mark_exhausted(root, acct, (text or "")[-200:], model)
            continue
        return result, acct, ""


def quota_hit(text):
    """agy dừng vì hết hạn mức (dòng lỗi, không phải nội dung Gemini viết)."""
    for line in (text or "").splitlines()[-60:]:
        low = line.lower()
        if QUOTA_RX.search(line) and ("error" in low or "exhausted" in low or "429" in line or "status" in low):
            return True
    return False


def models_stale(cached):
    return not cached.get("gemini") or time.time() - (cached.get("at") or 0) > MODELS_TTL


# ---- danh sách mô hình -----------------------------------------------------------------------------------------------
def models(acfg, root, force=False, fetch=True):
    """{"claude": [[id, nhãn]], "gemini": [[id, nhãn]], "at": …} — mô hình agy lấy từ `agy models` (cache 1 ngày).
    fetch=False: chỉ đọc cache (trang theo dõi tự làm mới ở luồng nền)."""
    path = os.path.join(root, ".usage", "agy-models.json")
    try:
        with open(path, encoding="utf-8") as f:
            cached = json.load(f)
    except (OSError, ValueError):
        cached = {}
    if fetch and (force or models_stale(cached)):
        try:
            res = subprocess.run([agy(acfg), "models"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, universal_newlines=True, errors="replace", timeout=60)
            items = []
            for line in res.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2 and re.match(r"^[a-z0-9][a-z0-9.\-]+$", parts[0].strip()):
                    items.append([parts[0].strip(), parts[1].strip()])
            if items:
                cached = {"at": time.time(), "gemini": items}
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cached, f, ensure_ascii=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    gem = cached.get("gemini") or []
    if not gem and acfg.get("gemini_model"):
        gem = [[acfg["gemini_model"], acfg["gemini_model"]]]
    return {"claude": [list(x) for x in CLAUDE_MODELS], "gemini": gem, "at": cached.get("at")}


# ---- Gemini sửa code (agy ghi được vào worktree) ---------------------------------------------------------------------
GIT_WRITE = ("log", "show", "diff", "status", "blame", "add", "commit", "grep", "rev-parse")
DENY_COMMANDS = ("git push", "git fetch", "git pull", "git remote", "git checkout", "git switch", "git branch",
                 "git reset", "git worktree", "git config", "git -c", "curl", "wget", "ssh", "scp", "docker", "rm",
                 "sudo")


def fix_settings(run_dir, trees, readable, extra_allow=()):
    """Quyền agy cho bước sửa code: đọc run_dir + repo gốc, ghi run_dir (worktree nằm trong đó), lệnh git / build hạn
    chế đúng như Claude (git -C <worktree> …, không push / fetch / checkout…)."""
    dirs = []
    for d in [run_dir] + list(readable):
        d = os.path.realpath(os.path.expanduser(d))
        if d and d != "/" and d not in dirs:
            dirs.append(d)
    allow = ["read_file(%s)" % d for d in dirs] + ["write_file(%s)" % os.path.realpath(run_dir)]
    for t in trees:
        allow += ["command(git -C %s %s)" % (t, c) for c in GIT_WRITE]
        allow += ["command(npm --prefix %s run build)" % t, "command(npm --prefix %s run lint)" % t]
    allow += ["command(git %s)" % c for c in GIT_WRITE]
    allow += ["command(%s)" % c for c in ("ls", "grep", "wc", "head", "tail")]
    for rule in extra_allow:  # quy tắc Claude dạng Bash(npm run build*) → command(npm run build)
        m = re.match(r"^Bash\((.+?)\*?\)$", rule)
        if m and not re.search(r"[*?]", m.group(1).strip()):
            allow.append("command(%s)" % m.group(1).strip())
    deny = ["write_file(%s)" % d for d in dirs if d != os.path.realpath(run_dir)
            and not d.startswith(os.path.realpath(run_dir) + os.sep)]
    deny += ["command(%s)" % c for c in DENY_COMMANDS]
    for t in trees:
        deny += ["command(git -C %s %s)" % (t, c.split(" ", 1)[1]) for c in DENY_COMMANDS if c.startswith("git ")]
    return {"permissions": {"allow": allow, "deny": deny}}


def no_push_env(env, repo_dirs):
    """Chặn thêm ở git: mọi remote của các repo đẩy lên URL không tồn tại (agy không push được kể cả lách quy tắc)."""
    env = dict(env if env is not None else os.environ)
    remotes = set()
    for d in repo_dirs:
        try:
            out = subprocess.run(["git", "-C", d, "remote"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 universal_newlines=True, timeout=20).stdout
            remotes.update(x.strip() for x in out.splitlines() if x.strip())
        except (OSError, subprocess.TimeoutExpired):
            pass
    pairs = [("remote.%s.pushurl" % r, "/nonexistent/op-watch-chan-push") for r in sorted(remotes)]
    pairs.append(("core.askPass", "/bin/false"))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env["GIT_CONFIG_KEY_%d" % i] = k
        env["GIT_CONFIG_VALUE_%d" % i] = v
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


TOOL_MAP = {"read_file": "Read", "view_file": "Read", "edit_file": "Edit", "replace_file_content": "Edit",
            "multi_replace_file_content": "Edit", "write_file": "Write", "write_to_file": "Write",
            "run_command": "Bash", "grep_search": "Grep", "find_by_name": "Glob", "list_dir": "Glob"}


class EventConverter:
    """Sự kiện stream-json của agy → sự kiện dạng Claude (claude.jsonl) để trang / kiểm tra cũ đọc được.
    agy gửi chữ theo từng mẩu (text_delta) nên gom theo step_index, đủ (state DONE) mới ghi."""

    def __init__(self):
        self.text, self.seen = {}, set()

    def feed(self, ev):
        """Trả danh sách sự kiện dạng Claude (có thể rỗng)."""
        kind = ev.get("event")
        if kind == "step_update":
            st = ev.get("step_update") or {}
            stype, idx, done = st.get("step_type"), st.get("step_index"), st.get("state") == "DONE"
            if stype == "agent_response":
                self.text[idx] = self.text.get(idx, "") + (st.get("text_delta") or "")
                if not done:
                    return []
                text = self.text.pop(idx, "").strip()
                return [{"type": "assistant", "engine": "gemini",
                         "message": {"content": [{"type": "text", "text": text}]}}] if text else []
            if stype == "tool" and not done and idx not in self.seen:  # ghi thao tác một lần lúc bắt đầu
                self.seen.add(idx)
                info = st.get("tool_info") or {}
                name = st.get("tool_name") or info.get("name") or "tool"
                params = info.get("parameters") or {}
                path = params.get("Path") or params.get("AbsolutePath") or params.get("TargetFile") or \
                    params.get("FilePath") or params.get("SearchPath") or params.get("DirectoryPath") or ""
                cname = TOOL_MAP.get(name, name)
                if cname in ("Read", "Edit", "Write"):
                    inp = {"file_path": path}
                elif cname == "Bash":
                    inp = {"command": params.get("CommandLine") or params.get("Command") or ""}
                else:
                    inp = {"pattern": params.get("Query") or params.get("Pattern") or "", "path": path}
                return [{"type": "assistant", "engine": "gemini",
                         "message": {"content": [{"type": "tool_use", "name": cname, "input": inp}]}}]
            if stype == "tool" and done and (st.get("tool_info") or {}).get("error"):
                return [{"type": "system", "subtype": "tool_error", "engine": "gemini",
                         "message": str(st["tool_info"]["error"])[:500]}]
            return []
        if kind == "result":
            r = ev.get("result") or {}
            status = str(r.get("status") or "")
            return [{"type": "result", "engine": "gemini", "is_error": status.upper() != "SUCCESS",
                     "result": r.get("response") or r.get("error") or status, "subtype": status.lower(),
                     "usage": r.get("usage") or {}}]
        return []


def run_gemini_fix(acfg, root, prompt, run_dir, trees, readable, model, timeout_s, append=False, extra_allow=(),
                   log=None, resume_note=""):
    """
    Bước sửa code bằng Gemini (agy chế độ ghi). Thao tác ghi vào claude.jsonl dạng Claude (trang theo dõi, kiểm tra
    đọc đặc tả dùng chung); bản gốc của agy ở gemini-fix.jsonl. Trả (mã thoát, tài khoản, lý do dừng).
    """
    jsonl = os.path.join(run_dir, "claude.jsonl")
    raw = os.path.join(run_dir, "gemini-fix.jsonl")
    errp = os.path.join(run_dir, "gemini-fix.err")
    settings = fix_settings(run_dir, trees, readable, extra_allow)
    from op_autofix import gemini_prompt_arg  # tránh import vòng lúc nạp module
    cwd = trees[0] if trees else run_dir
    calls = []

    def runner(env):
        # Tài khoản trước hết hạn mức giữa chừng → tài khoản sau làm tiếp trên cùng worktree (nối nhật ký).
        again = bool(calls)
        calls.append(1)
        arg = gemini_prompt_arg(prompt + (resume_note if again else ""), [run_dir])
        cmd = [agy(acfg), "-p", arg, "--output-format", "stream-json", "--settings", json.dumps(settings),
               "--print-timeout", "%ds" % timeout_s]
        if model:
            cmd += ["--model", model]
        env = no_push_env(env, trees)
        text, conv = [], EventConverter()
        mode = "a" if append or again or os.path.exists(raw) else "w"
        with open(jsonl, "a" if append or again else "w", encoding="utf-8") as out, \
                open(raw, mode, encoding="utf-8") as rawf, open(errp, mode, encoding="utf-8") as errf:
            out.write(json.dumps({"type": "system", "subtype": "init", "engine": "gemini", "model": model},
                                 ensure_ascii=False) + "\n")
            out.flush()
            try:
                p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=errf, stdin=subprocess.DEVNULL,
                                     universal_newlines=True, errors="replace", env=env)
            except OSError as ex:
                return str(ex), 127
            deadline = time.time() + timeout_s + 120
            for line in p.stdout:
                rawf.write(line)
                rawf.flush()
                try:
                    ev = json.loads(line)
                except ValueError:
                    text.append(line)  # dòng không phải JSON = thông báo của agy (lỗi, đăng nhập…)
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("event") == "result":  # chỉ soi lỗi khi agy báo không thành công (chữ Gemini viết bỏ qua)
                    r = ev.get("result") or {}
                    if str(r.get("status") or "").upper() != "SUCCESS":
                        text.append("status %s error %s %s" % (r.get("status") or "", r.get("error") or "",
                                                              str(r.get("response") or "")[-500:]))
                for c in conv.feed(ev):
                    out.write(json.dumps(c, ensure_ascii=False) + "\n")
                    out.flush()
                if time.time() > deadline:
                    p.kill()
                    break
            try:
                code = p.wait(timeout=60)
            except subprocess.TimeoutExpired:
                p.kill()
                code = -9
        with open(errp, encoding="utf-8", errors="replace") as f:
            text.append(f.read()[-5000:])
        return "\n".join(text)[-20000:], code

    code, acct, why = run_agy(acfg, root, model, runner)
    if log:
        log("Gemini sửa code: %s (mã %s%s)" % (acct["name"] if acct else "-", code, ", " + why if why else ""))
    return (code if code is not None else 1), acct, why


# ---- đăng nhập tài khoản agy từ trang theo dõi ------------------------------------------------------------------------
class LoginSession:
    """
    Chạy `agy` tương tác trong pty với HOME của tài khoản: chọn "Google OAuth", lấy link đăng nhập để trang hiện ra;
    người dùng mở link, đăng nhập Google, dán mã (authorization code) lên trang → ghi vào pty. Xong kiểm tra bằng /usage.
    """
    ANSI = re.compile(r"\x1b\[[0-9;?>$<=]*[A-Za-z~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]")

    def __init__(self, acfg, acct):
        import threading
        self.acfg, self.acct = acfg, acct
        self.raw, self.url, self.state, self.error = b"", "", "starting", ""
        self.started = time.time()
        self.lock = threading.Lock()
        self.proc, self.master = None, None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import fcntl
        import pty
        import select
        import struct
        import termios
        try:
            if self.acct.get("home"):
                os.makedirs(self.acct["home"], mode=0o700, exist_ok=True)
            env = account_env(self.acct) or dict(os.environ)
            env.update(BROWSER="/bin/true", TERM="xterm-256color")
            for k in ("DISPLAY", "WAYLAND_DISPLAY"):
                env.pop(k, None)  # không tự mở trình duyệt trên máy chạy dịch vụ
            self.master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 400, 0, 0))
            self.proc = subprocess.Popen([agy(self.acfg)], stdin=slave, stdout=slave, stderr=slave, env=env,
                                         cwd=self.acct.get("home") or os.path.expanduser("~"), start_new_session=True)
            os.close(slave)
            chose = False
            while self.proc.poll() is None and time.time() - self.started < 900:
                r, _, _ = select.select([self.master], [], [], 0.5)
                if r:
                    try:
                        data = os.read(self.master, 65536)
                    except OSError:
                        break
                    with self.lock:
                        self.raw = (self.raw + data)[-200000:]
                text = self.text()
                if not chose and "Select login method" in text:
                    time.sleep(0.5)
                    os.write(self.master, b"\r")  # 1. Google OAuth (mục đầu, đang chọn sẵn)
                    chose = True
                if not self.url:
                    url = self._find_url()
                    if url:
                        self.url, self.state = url, "waiting_code"
            if self.state not in ("ok", "cancelled", "checking"):
                self.state = "ended"
        except Exception as ex:  # noqa: BLE001
            self.state, self.error = "error", str(ex)[:200]

    def text(self):
        with self.lock:
            raw = self.raw.decode("utf-8", "replace")
        return self.ANSI.sub("", raw)

    def _find_url(self):
        with self.lock:
            raw = self.raw.decode("utf-8", "replace")
        m = re.search(r"\x1b\]8;[^;]*;(https://accounts\.google\.com/[^\x07\x1b]+)", raw)  # link OSC 8
        if m:
            return m.group(1)
        text = self.text()
        m = re.search(r"(https://accounts\.google\.com/\S.*?)(Copy and paste|Click here|$)", text, re.S)
        if not m or "Copy and paste" not in text:
            return ""
        return re.sub(r"\s+", "", m.group(1))

    def submit_code(self, code, root, wait=45):
        """Dán mã đăng nhập; chờ agy lưu token rồi hỏi /usage. Trả (thành công, thông báo)."""
        code = (code or "").strip()
        if not re.match(r"^[A-Za-z0-9/_\-.~%#=&?:]{10,600}$", code):
            return False, "mã đăng nhập không hợp lệ"
        if not self.proc or self.proc.poll() is not None or self.master is None:
            return False, "phiên đăng nhập đã kết thúc — bấm thêm lại"
        self.state = "checking"
        os.write(self.master, code.encode() + b"\r")
        deadline = time.time() + wait
        while time.time() < deadline:
            time.sleep(4)
            low = self.text()[-3000:].lower()
            if re.search(r"invalid (grant|code)|failed to (sign|log) ?in|authentication failed", low):
                self.state, self.error = "waiting_code", "agy báo mã không đúng / hết hạn — mở lại link lấy mã mới"
                return False, self.error
            data = probe(self.acfg, root, self.acct, timeout=60)
            if data.get("login") and data.get("groups"):
                self.state = "ok"
                self.close()
                return True, "đã đăng nhập"
        self.state = "waiting_code"
        return False, "chưa thấy đăng nhập xong — thử dán lại mã hoặc mở lại link"

    def close(self):
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        finally:
            if self.master is not None:
                try:
                    os.close(self.master)
                except OSError:
                    pass
                self.master = None

    def brief(self):
        return {"name": self.acct["name"], "slug": self.acct["slug"], "url": self.url, "state": self.state,
                "error": self.error, "started": self.started}
