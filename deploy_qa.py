#!/usr/bin/env python3
"""
deploy_qa: deploy code mới lên server test (DEPLOY_HOST / DEPLOY_FE_URL trong .env) rồi QA tự động từng ticket trên server thật.
Chạy sau mỗi lần merge_to_dev (12h / 18h), hoặc tay: deploy_qa.py [--dry-run] [--qa SOAR-x ...].

1. Có gì mới: FE = commit trên origin/dev-ss sau commit "update version" gần nhất; BE = commit của origin/develop-ss
   chưa có trong origin/release-ss/lastest-k8s.
2. FE: worktree dev-ss → ./build-and-deploy.sh dev (gắn git tag v<VERSION>) → commit "update version <VERSION>" lên dev-ss → soar-fe-ss-<VERSION>.tar lên
   ~/soar_v2.0/images → docker load → đổi image service soar-fe-nginx trong docker-compose.yml (có backup).
3. BE: worktree release-ss/lastest-k8s → merge origin/develop-ss, push → SOAR/docker/dev/build-image.sh soar-be-ss-lastest-k8s:<X.Y.Z> (feat → tăng MINOR, còn lại PATCH; nhánh chưa có script → docker build)
   → tar lên images → docker load → đổi image service service-product-content (có backup).
4. Đưa image mới vào chạy theo DEPLOY_STRATEGY (mặc định bluegreen: container tạm <tên>-next chạy bản mới, kiểm tra
   sống, nginx trỏ sang, tạo lại container chính, trỏ về, xoá tạm — bản mới không lên thì giữ bản cũ; xem rollout()),
   chờ FE đúng version + API sống.
5. QA từng ticket (của mình, đang Resolved) có commit trong bản deploy: Claude test trên server qua soar_api.py.
   ĐẠT → comment bằng chứng + chuyển người phụ trách sang QA (QA_USER_NAME). KHÔNG ĐẠT / KHÔNG TỰ TEST ĐƯỢC → chỉ báo.
  KHÔNG RÕ YÊU CẦU → không test, comment điểm chưa rõ + câu hỏi, chuyển UNREVIEWED.

Cấu hình server + tài khoản test: biến DEPLOY_* / QA_* trong .env và/hoặc ~/.config/op-watch/deploy.json (chmod 600).
"""

import argparse
import base64
import fcntl
import hashlib
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import traceback
import urllib.error
import urllib.request
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import op_autofix as af  # noqa: E402
import agents as AG  # noqa: E402  engine + mô hình theo bước, nhiều tài khoản agy
import op_watch  # noqa: E402

import envconf  # noqa: E402
import runstate  # noqa: E402
import projects as P  # noqa: E402
import fix_checklist as FC  # noqa: E402
import qa_issues  # noqa: E402

_PROJ = {}  # dự án đang deploy / QA (load ghi) — để ghi tên dự án vào thông báo khi có nhiều dự án


def _label(text):
    """"**DEPLOY 86** msg" → "**DEPLOY 86** [Dự án] msg" khi khai báo nhiều dự án (tag giữ nguyên cho trang theo dõi)."""
    if not _PROJ.get("multi") or not _PROJ.get("name"):
        return text
    m = re.match(r"^(\*\*[^*]+\*\*|\[[^\]]+\]) ?", text)
    return ("%s [%s] %s" % (m.group(1), _PROJ["name"], text[m.end():])) if m else "[%s] %s" % (_PROJ["name"], text)


def inbox(cfg, text):
    af.inbox(cfg, _label(text))


def notify(title, body):
    af.notify(_label(title), body)

DEPLOY_CONFIG = envconf.DEPLOY_CONFIG
SOAR_API = os.path.join(os.path.dirname(os.path.abspath(__file__)), "soar_api.py")
UI_CHECK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_check.py")
DEFAULTS = {
    "fe_service": "soar-fe-nginx",
    "be_service": "service-product-content",
    "fe_image": "soar-fe-ss",
    "be_image": "soar-be-ss-lastest-k8s",
    "be_release_branch": "release-ss/lastest-k8s",
    # Version BE dạng MAJOR.MINOR.PATCH: chưa thấy bản X.Y.Z nào (image soar-be* trên server / be-images.json) thì
    # tính tiếp từ số này (bản đầu = 2.1.5 hoặc 2.2.0).
    "be_version_floor": "2.1.4",
    "qa_user_id": 0,           # id người QA trên OpenProject — đặt QA_USER_ID trong .env
    "qa_user_name": "QA",
    "wait_minutes": 15,
    "alive_wait_minutes": 5,   # chưa deploy gì: chờ server sống tối đa N phút trước khi QA
    "be_restart_tries": 3,     # BE thoát sau compose up (DB chưa sẵn sàng) → docker start lại tối đa N lần
    # compose up lỗi (vd playbook chưa kịp healthy khi cả stack recreate → nginx/bootstrap chưa được start):
    # chờ rồi chạy lại "docker compose up -d" (không recreate) tối đa N lần.
    "compose_retry_tries": 3,
    "compose_retry_wait_seconds": 45,
    # QA bằng Gemini (agy, chỉ đọc): mỗi vòng Gemini trả JSON các request cần gọi, tool gọi qua soar_api.py rồi gửi
    # kết quả lại. "claude" = Claude headless tự gọi soar_api.py (tốn hạn mức Claude).
    "qa_engine": "gemini",
    "qa_rounds": 6,
    # Ticket phụ thuộc thời gian (cảnh báo / leo thang SLA, lịch chạy, hết hạn…): Gemini trả wait_minutes để công cụ chờ
    # tới mốc rồi mới chạy vòng sau (SOAR-1495: thông báo chỉ phát sinh sau 15–21 phút). Mỗi lần chờ tối đa
    # qa_wait_max_minutes, cả lượt QA tối đa qa_wait_total_minutes; vòng chờ được cộng thêm (tối đa qa_wait_extra_rounds).
    "qa_wait_max_minutes": 30,
    "qa_wait_total_minutes": 45,
    "qa_wait_extra_rounds": 2,
    # Ticket theo mốc thời gian (time_based): chuỗi tạo dữ liệu → thao tác → chờ → đọc kết quả cần nhiều vòng hơn
    # (SOAR-1497: 6 vòng hết khi còn đang dò API, chưa kịp tạo sự việc).
    "qa_rounds_time_based": 10,
    # Deploy chờ các lượt QA đang chạy trên server xong rồi mới đổi server (trước đây job merge + deploy của chính tool
    # làm hỏng lượt QA đang chạy — SOAR-1316 17/11). Quá thời gian thì vẫn deploy (lượt QA tự dừng vì server đổi).
    "deploy_wait_qa_minutes": 60,
    # QA chờ lượt deploy đang chạy xong rồi mới bắt đầu.
    "qa_wait_deploy_minutes": 40,
    # Lệnh deploy repo tuỳ chỉnh (vd build FLOW) không in dòng nào trong chừng ấy phút → coi là treo, huỷ cả nhóm tiến
    # trình (18/11: bun install --production → postinstall redis-memory-server chờ mạng 37 phút, chặn cả đợt merge).
    "deploy_idle_minutes": 10,
    # Kiểm tra tài khoản registry trước khi build (FE đẩy image, repo tuỳ chỉnh đọc tag qua Gitea API): sai mật khẩu thì
    # bỏ phần đó ngay với lỗi rõ ràng thay vì build xong mới "unauthorized" (17/11: mất nửa ngày FE không lên server).
    "registry_host": "git2.cytech.ai",
    "registry_env_file": "~/.git2.env",
    # tài khoản tester được phép dùng khi ticket ghi sẵn tên + mật khẩu (vd tài khoản tenancy con) — đặt trong
    # deploy.json "qa_ticket_accounts" hoặc QA_TICKET_ACCOUNTS (cách nhau dấu phẩy) trong .env
    "qa_ticket_accounts": [],
    # trạng thái OpenProject (id) của ticket giao cho mình cũng được QA lại trên server; ĐẠT → chuyển Resolved + người QA
    # (vd [98] = Review). Đặt trong deploy.json "qa_review_status_ids" hoặc QA_REVIEW_STATUSES=98 trong .env
    "qa_review_status_ids": [],
    "qa_model": "gemini-4-hydrogen-medium",
    "qa_calls_per_round": 8,
    # Giới hạn MỖI lần gọi Gemini khi QA (một vòng bình thường ~1 phút). Hết giờ thì thử lại vòng đó 1 lần —
    # trước đây dùng chung GEMINI_TIMEOUT (900s) và treo là bỏ luôn ticket.
    "qa_call_timeout": 240,
    "be_container": "soar",
    # QA ĐẠT → đọc log container BE (docker logs, chỉ đọc) trong khoảng thời gian QA; có lỗi BE (ERROR trên luồng xử lý
    # request / lỗi SQL như "does not exist", SQLGrammarException) → hạ thành KHÔNG ĐẠT. Tắt: QA_BE_LOG_CHECK=0.
    "qa_be_log_check": True,
    # Chỉ tính ERROR trên luồng xử lý request HTTP (tên luồng khớp regex này, vd "io-8888-exec-12") — job nền
    # (scheduler, HealthCheckTestConnectionJob…) lỗi định kỳ không tính; lỗi SQL thì tính trên mọi luồng.
    "qa_be_log_threads": r"exec-\d+",
    # dòng log khớp một trong các regex này thì bỏ qua (lỗi nền biết trước, không liên quan ticket)
    "qa_be_log_ignore": [],
    "qa_parallel": 3,  # số ticket QA (Gemini) chạy cùng lúc trên server 86
    # Request gặp 502/503/504 / lỗi kết nối: chờ server lên lại tối đa chừng này phút rồi gọi lại.
    "server_retry_minutes": 10,
    # QA trên server KHÔNG ĐẠT → Claude (autofix) kiểm chứng báo cáo QA rồi sửa tiếp; quá số lần này vẫn không đạt
    # thì chuyển UNREVIEWED để người xem.
    "qa_fail_autofix_max": 2,
    # DELETE chỉ cho các đường dẫn khớp (dữ liệu QA tự tạo khi test, ví dụ huỷ báo cáo kết quả AI của cảnh báo).
    "qa_delete_allow": [r"^/api/v1/alerts/[^/?]+/ai-feedback/?$"],
    # ---- Cách đưa image mới vào chạy (rollout, xem README "Deploy không dừng trang") ----
    # bluegreen: dựng container tạm <container>-next chạy image mới → kiểm tra sống → nginx trỏ sang tạm → tạo lại
    #            container chính bằng image mới → nginx trỏ lại chính → xoá tạm. Lỗi trước khi chuyển: xoá tạm, trả
    #            image cũ vào docker-compose.yml, trang giữ bản cũ. Server chưa tách upstream nginx → tự dùng "service".
    # service:   chỉ tạo lại service đổi image (--no-deps) rồi reload nginx — trang dừng vài chục giây / ~1 phút (BE).
    # recreate:  cách cũ, docker compose up -d --force-recreate CẢ stack (dễ sập cả trang nếu playbook unhealthy).
    "deploy_strategy": "bluegreen",
    "bg_parts": ["fe", "be"],          # phần nào dùng bluegreen (phần còn lại dùng service)
    "nginx_container": "soar-https-nginx",
    "nginx_service": "soar-https-nginx",
    "fe_container": "soar-fe",         # container_name của fe_service (BE: be_container)
    "bg_fe_upstream": "soar_frontend_4443",
    "bg_be_upstream": "soar_backend_4443",
    # File upstream riêng trong thư mục mount vào /etc/nginx/conf.d (đường dẫn tương đối DEPLOY_BASE); deploy ghi đè.
    "bg_fe_upstream_file": "nginx-config/op-watch-upstream-fe.conf",
    "bg_be_upstream_file": "nginx-config/op-watch-upstream-be.conf",
    "bg_fe_port": 3000,
    "bg_be_port": 8888,
    "bg_next_suffix": "-next",
    "bg_health_minutes": 10,           # chờ container tạm / chính sống tối đa N phút
    "bg_drain_seconds": 15,            # sau khi trỏ nginx về chính: chờ request dở trên container tạm xong rồi mới xoá
    "bg_be_health_path": "/actuator/health/container",  # /actuator/health cần token từ BE 2.1.9 (SOAR-3050)
    # BE tạm nhận thêm alias mạng = be_container ("soar") để service nội bộ (playbook gọi http://soar:8888) không lỗi
    # trong lúc container chính tạo lại.
    "bg_be_aliases": True,
    # BE có migration Liquibase phá cấu trúc (drop / rename cột, bảng…): fallback = dùng "service" cho BE (dừng bản
    # cũ trước khi bản mới migrate); ignore = vẫn bluegreen (bản cũ có thể lỗi SQL vài phút trong lúc chạy song song).
    "bg_be_destructive": "fallback",
    # Bảng cấu hình chung của server test: chụp trước mỗi lượt QA, QA đổi gì (vd thời hạn mật khẩu = 1 giây để test
    # SOAR-3062) thì trả lại sau — QA có thể tự khoá mình (token hết hạn) trước khi kịp hoàn trả bằng API.
    "qa_db_container": "postgres_soar",
    "qa_db_name": "soar_ss",
    "qa_restore_tables": ["general_configuration"],
}

# Biến .env cho phần rollout (đọc thẳng ở đây, không cần sửa envconf.DEPLOY_ENV).
ROLLOUT_ENV = {
    "DEPLOY_STRATEGY": ("deploy_strategy", "str"),
    "DEPLOY_BLUEGREEN_PARTS": ("bg_parts", "list"),
    "DEPLOY_NGINX_CONTAINER": ("nginx_container", "str"),
    "DEPLOY_NGINX_SERVICE": ("nginx_service", "str"),
    "DEPLOY_FE_CONTAINER": ("fe_container", "str"),
    "DEPLOY_BG_FE_UPSTREAM": ("bg_fe_upstream", "str"),
    "DEPLOY_BG_BE_UPSTREAM": ("bg_be_upstream", "str"),
    "DEPLOY_BG_FE_UPSTREAM_FILE": ("bg_fe_upstream_file", "str"),
    "DEPLOY_BG_BE_UPSTREAM_FILE": ("bg_be_upstream_file", "str"),
    "DEPLOY_BG_FE_PORT": ("bg_fe_port", "int"),
    "DEPLOY_BG_BE_PORT": ("bg_be_port", "int"),
    "DEPLOY_BG_NEXT_SUFFIX": ("bg_next_suffix", "str"),
    "DEPLOY_BG_HEALTH_MINUTES": ("bg_health_minutes", "int"),
    "DEPLOY_BG_DRAIN_SECONDS": ("bg_drain_seconds", "int"),
    "DEPLOY_BG_BE_HEALTH_PATH": ("bg_be_health_path", "str"),
    "DEPLOY_BG_BE_ALIASES": ("bg_be_aliases", "bool"),
    "DEPLOY_BG_BE_DESTRUCTIVE": ("bg_be_destructive", "str"),
    "QA_BE_LOG_CHECK": ("qa_be_log_check", "bool"),
    "QA_DB_CONTAINER": ("qa_db_container", "str"),
    "QA_DB_NAME": ("qa_db_name", "str"),
    "QA_RESTORE_TABLES": ("qa_restore_tables", "list"),
}
STRATEGIES = ("bluegreen", "service", "recreate")

FAIL_COUNT = os.path.join(envconf.autofix_root(), "qa-fail-count.json")
# Rule rút ra từ các lần Claude kết luận QA SAI (op_autofix.report_qa_wrong ghi thêm); đưa vào prompt mọi lần QA sau.
QA_RULES = os.path.join(envconf.autofix_root(), "qa-rules.md")
QA_TOOL_ERROR = "(lỗi công cụ QA — QA lại lượt sau)"


def load_qa_rules(limit=24000):
    """Nội dung qa-rules.md (giữ phần mới nhất nếu quá dài) để chèn vào prompt QA."""
    try:
        with open(QA_RULES, encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        return "(chưa có)"
    if len(text) > limit:
        text = "…\n" + text[-limit:].split("\n", 1)[-1]
    return text or "(chưa có)"


REPEAT_RX = re.compile(r"\{\{rep:(.{1,20}?):(\d{1,6})\}\}", re.S)


def expand_repeat(text, notes):
    """{{rep:<chuỗi>:<số lần>}} → chuỗi lặp đúng số lần (model tự gõ chuỗi dài hay đếm sai). Ghi chú độ dài vào notes."""
    if not text or "{{rep:" not in text:
        return text

    def sub(m):
        n = min(int(m.group(2)), 200000)
        out = m.group(1) * n
        notes.append("{{rep:%s:%s}} → %d ký tự" % (m.group(1), m.group(2), len(out)))
        return out
    return REPEAT_RX.sub(sub, text)
# Có file này = đang QA trên server: đợt test lại bằng Gemini (op_autofix --review) chờ, nhường agy cho QA.
QA_ACTIVE = os.path.join(envconf.autofix_root(), ".qa-active")  # chỉ để tương thích; trạng thái thật: runstate.qa_state
AUTOFIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "op_autofix.py")

PENDING = os.path.join(envconf.autofix_root(), "qa-pending.json")
# Log docker compose (deploy server) ghi từng dòng trong lúc chạy để dashboard theo dõi trực tiếp.
COMPOSE_LIVE = os.path.join(envconf.autofix_root(), ".compose-live.log")
COMPOSE_STATE = os.path.join(envconf.autofix_root(), ".compose-live.json")
TRANSIENT = re.compile(r"^HTTP 50[234]\b|URLError|Connection refused|Connection reset|timed out|RemoteDisconnected",
                       re.M)


def is_transient(out):
    """Lỗi tạm của server (đang khởi động lại / mất kết nối). Có dòng "HTTP xxx" thì chỉ 502/503/504 mới tính: thân
    response 200 có thể chứa chữ "timed out" / "Connection refused" (vd /api/v1/healthchecks/alerts liệt kê lỗi SMTP —
    SOAR-3004 bị dừng QA oan vì thế)."""
    head = out[:3000]
    st = _HTTP_LINE.search(head[:300])
    if st:
        return st.group(1) in ("502", "503", "504")
    return bool(TRANSIENT.search(head))


class ServerChanged(Exception):
    """Server 86 bị người khác deploy / restart / không phản hồi trong lúc QA: kết quả ticket đang test không dùng."""

QA_PROMPT = """Bạn là QA tự động, kiểm tra lại bug {display_id} — {subject} trên MÔI TRƯỜNG TEST THẬT (server 86) sau khi
bản sửa đã được deploy ({deployed}). Chạy nền, không có người theo dõi.

## Tài liệu
- Ticket (mô tả, bước tái hiện, comment, kết quả mong đợi): {qa_dir}/ticket/ticket.md ; ảnh: {qa_dir}/ticket/images/
- Bản sửa (diff các commit): {qa_dir}/diff.md

## Công cụ gọi server (DUY NHẤT)
`python3 {soar_api} <METHOD> <đường dẫn API | URL FE> [body JSON | @file]` — tự đăng nhập tài khoản QA mặc định.
Ví dụ: `python3 {soar_api} GET /api/v1/...`, `python3 {soar_api} POST /api/v1/... '{{"a":1}}'`,
`python3 {soar_api} UPLOAD /api/v1/file-attachments/upload file=@{qa_dir}/a.txt type=1 caseId=5`,
`python3 {soar_api} --header 'Accept-Language: en' GET ...`, FE tĩnh: `python3 {soar_api} GET {fe_url}/index.html`.
Chạy `python3 {soar_api}` không tham số để xem hướng dẫn. File test tạm: ghi trong {qa_dir}.
Giao diện thật (trình duyệt, tự đăng nhập tài khoản trong ticket): ghi bước JSON vào {qa_dir}/ui/<tên>.json rồi
`python3 {ui_check} {qa_dir}/ui/<tên>.json` — hướng dẫn bước ở đầu file {ui_check}; ảnh ra {qa_dir}/ui/<tên>-shots/
(xem bằng Read), chụp có khoanh đỏ vùng cần chú ý: {{"screenshot": "ten", "mark": ["css"], "note": "…"}}.

## Làm
1. Tái hiện đúng các bước trong ticket (Reopened thì theo comment tester gần nhất), so với kết quả mong đợi.
   Thử thêm 1-2 trường hợp lân cận dễ hỏng.
2. Bug chỉ thấy trên giao diện (màu, focus, nhãn trình đọc màn hình, bố cục…): kiểm tra bundle FE đã deploy
   (index.html → file /assets/*.js liên quan) có đúng thay đổi trong diff không. Không đủ chắc → KHÔNG TỰ TEST ĐƯỢC.
3. AN TOÀN — môi trường dùng chung với tester: không xoá dữ liệu không do mình tạo; dữ liệu test đặt tên bắt đầu
   `QA_AUTO_` và dọn lại nếu API cho phép. Được TẠM đổi trạng thái dữ liệu có sẵn mà ticket nêu để dựng điều kiện tái hiện
   (vd bật hạn chế sự việc, đổi cấu hình): GET ghi giá trị cũ trước, test xong trả lại ngay và GET kiểm tra; ghi vào
   "Ghi chú". Không vì phải dựng điều kiện mà kết luận KHÔNG TỰ TEST ĐƯỢC.
   Không gọi host khác. Tài khoản: mặc định của soar_api; tài khoản test QA_AUTO_* tự tạo; hoặc tài khoản tester ghi
   trong ticket nếu tên thuộc [{ticket_accounts}] hoặc bắt đầu `auto_` (`--as <tên> --password '<mật khẩu trong
   ticket>'` lần đầu) — bug phân quyền phải test bằng cả tài khoản được thấy lẫn không được thấy — KHÔNG
   đổi mật khẩu / thông tin / trạng thái của tài khoản tester, chỉ sửa / xoá dữ liệu do mình tạo.

4. Ticket KHÔNG RÕ RÀNG — đọc cả mô tả, comment, diff mà vẫn không xác định được cần kiểm tra gì: không có bước tái hiện
   lẫn kết quả mong đợi, mô tả mâu thuẫn với comment, hoặc không biết màn hình / API / dữ liệu nào → KHÔNG test (không
   gọi request), kết luận KHÔNG RÕ YÊU CẦU; phần kết quả nêu cụ thể điểm nào chưa rõ và 1-3 câu hỏi cần tester / BA trả lời.
   Chỉ dùng khi thật sự không suy ra được; thiếu vài chi tiết nhưng vẫn kiểm tra được theo diff + ticket thì vẫn test.

5. TRUNG THỰC VỚI BẰNG CHỨNG (bắt buộc):
   - MỌI response HTTP 5xx (500, 501…) gặp trong lần QA đều phải ghi vào Kết quả + Bằng chứng (request + response) và
     nghĩa là KHÔNG ĐẠT — kể cả khi request đó không phải trọng tâm ticket (lỗi server là lỗi, không bỏ qua).
   - Chỉ được nói một chức năng "chạy / tải bình thường / hiển thị đúng" khi có response hoặc ảnh / chữ đọc được TRONG
     LẦN QA NÀY cho thấy điều đó. Đọc được chữ menu / tiêu đề trang KHÔNG chứng minh danh sách đã tải dữ liệu.
   - Bản sửa có phần BE: ĐẠT cần ít nhất một request API (không phải đọc mã FE) liên quan tính năng trả 2xx với dữ liệu
     đúng; chỉ kiểm tra được mã FE thì kết luận KHÔNG TỰ TEST ĐƯỢC.
   Tool tự kiểm tra lại sau QA: có HTTP 5xx / log BE có lỗi trong lúc QA → tự hạ ĐẠT thành KHÔNG ĐẠT.

## Báo cáo (bắt buộc)
Ghi {qa_dir}/qa.md bằng tiếng Việt. Dòng đầu đúng một trong: `QA: ĐẠT` | `QA: KHÔNG ĐẠT` | `QA: KHÔNG TỰ TEST ĐƯỢC` |
`QA: KHÔNG RÕ YÊU CẦU`
## Kết quả — ngắn gọn cho tester: đã test gì, trên bản nào, kết quả (dùng làm comment ticket)
## Bằng chứng — từng request → mã HTTP + phần response quan trọng
## Ghi chú — dữ liệu đã tạo / đã dọn, điều chưa kiểm tra được
## Ảnh minh chứng — mỗi ảnh một dòng `- SAU: <đường dẫn ảnh> — <chú thích cho tester>` (ảnh chụp server, có khoanh
vùng) và `- TRƯỚC: {qa_dir}/ticket/images/<id>.png — <chú thích>` (ảnh gốc của tester, nếu có); tối đa 6, không có thì bỏ.
"""

# Quy tắc chống PASS giả / chấm sai (rút từ bộ QA_KIT của tester + các lần QA SAI); cố định trong code, không bị cắt như
# qa-rules.md. Chèn vào cả prompt QA Gemini lẫn Claude.
ANTI_FALSE_PASS = """# QUY TẮC CHỐNG PASS GIẢ / CHẤM SAI (BẮT BUỘC)
1. Kiểm NỘI DUNG, không chỉ mã HTTP: mọi bước kỳ vọng 4xx/5xx mà response là JSON của BE phải xem `data.code` (chuẩn
   UPPER_SNAKE_CASE, vd RESTRICTED_CASE_FORBIDDEN) và `data.detail`; response chứa tên class Java nội bộ (`com.cyai.`),
   chữ `Exception` / stack trace → bước đó SAI (lộ thông tin), ghi rõ trong evidence. Trang lỗi HTML của nginx / gateway
   (không phải JSON của BE) thì chỉ ghi chú, không áp quy tắc data.code.
2. Luôn có ĐỐI CHỨNG: mỗi bước phủ định (bị chặn, 4xx, danh sách rỗng) đi kèm ít nhất một request hợp lệ trên CÙNG endpoint
   trả 2xx (body đúng, tài khoản được phép) — để chứng minh 4xx / rỗng là do bản sửa chứ không do request sai. Bug phân
   quyền / cách ly: cặp tài khoản được thấy → 200 có dữ liệu, tài khoản không được thấy → 403/404 hoặc rỗng.
3. Body: dựng theo đúng payload màn hình gửi (SEARCH chỗ FE dựng body); bug validate / payload thì thử thêm `{}`, `null`,
   sai kiểu (`"abc"` thay số / boolean), body là mảng `[]` cho trường bug nêu — `{}` / `null` chỉ kỳ vọng 400 khi body /
   trường là bắt buộc; body tuỳ chọn mà trả 200 là đúng (dùng làm đối chứng). Bug phân quyền / "kiểm quyền trước
   validate": tài khoản KHÔNG quyền phải nhận 403 với MỌI biến thể body (hợp lệ, sai giá trị, `{}`, `null`, sai kiểu,
   mảng `[]`) trên MỌI endpoint ghi cùng controller / nhóm, không chỉ endpoint ticket nêu.
4. Dữ liệu trong ticket có thể đã đổi: GET trạng thái hiện tại của bản ghi ticket nêu TRƯỚC khi test; đã bị xoá / đổi
   trạng thái thì tìm bản ghi khác còn đúng ĐIỀU KIỆN BAN ĐẦU hoặc tự tạo QA_AUTO_* đúng điều kiện; dữ liệu sẵn có cho
   nhóm cần kiểm bằng 0 thì tự tạo dữ liệu dương tính — "200, 0 kết quả" không chứng minh được bản sửa.
5. Verify độc lập: comment "Đạt" / "đã sửa" của dev hay lần verify cũ không phải bằng chứng; tự tái hiện trong lần QA này.
6. Thao tác ghi kỳ vọng bị từ chối (4xx): GET xác nhận trạng thái khiến nó bị từ chối trước; nếu server lại trả 2xx (đã
   ghi thật) → ghi id bản ghi vào notes, trả lại / dọn ngay nếu là dữ liệu QA_AUTO_*.
7. Thao tác chỉ được làm một lần (duyệt, tiếp nhận, tạo trùng…) → gửi 2 request đồng thời (parallel) và kiểm chỉ 1 thành công.
8. Thay đổi cấu hình / phân quyền / phê duyệt → kiểm thêm nhật ký hoạt động (`log-actions`) có ghi đúng thao tác.
9. Phạm vi kết luận: KHÔNG ĐẠT khi còn lỗi trên cùng endpoint / chức năng mà KẾT QUẢ MONG ĐỢI của ticket nêu (kể cả biến thể
   payload ticket gọi chung như "payload không hợp lệ") hoặc trong phạm vi dev cam kết ở comment, hoặc CÙNG LOẠI lỗi (cùng
   nguyên nhân) còn ở endpoint / màn hình cùng nhóm (cùng controller, cùng màn hình) — tester verify cả nhóm. Lỗi 4xx / sai logic ở
   endpoint / chức năng KHÁC → ghi vào notes dạng `LỖI MỚI NGOÀI PHẠM VI: <endpoint> — <hiện tượng> — <request>` để
   tester tách bug mới, không làm đổi kết luận (riêng HTTP 5xx vẫn theo quy tắc 5xx ở trên).
10. Test theo LOẠI lỗi, không chỉ ví dụ của ticket: ví dụ trong ticket là tối thiểu; tester verify bằng các biến thể trong
   checklist dưới đây. Mỗi biến thể thuộc loại lỗi của ticket phải có ít nhất một request trong lần QA này; biến thể
   nào chưa test được thì ghi rõ trong notes, không kết luận ĐẠT chỉ dựa vào ví dụ của ticket.
""" + FC.VARIANT_CHECKLIST + "\n"


GEMINI_QA_PROMPT = """KHÔNG dùng bất kỳ công cụ nào (không chạy lệnh, không đọc file, không gọi mạng). Một chương trình khác gọi
API giúp bạn và gửi lại kết quả ở vòng sau. Việc của bạn chỉ là trả về JSON đúng schema.

Bạn là QA, kiểm tra lại bug {display_id} trên MÔI TRƯỜNG TEST THẬT (server 86) sau khi bản sửa đã deploy ({deployed}).
Làm ĐÚNG như mô tả trong ticket: tái hiện các bước tái hiện (ticket Reopened thì theo comment tester gần nhất) và so với
KẾT QUẢ MONG ĐỢI của ticket. Không mở rộng sang việc khác ngoài ticket.

Gọi API: mỗi phần tử `calls` gồm
- method: GET | POST | PUT | PATCH | UPLOAD (multipart) | SEARCH | API | UI | LOG | DELETE (chỉ cho: {delete_allow})
- API: tra MÃ NGUỒN BE (controller + DTO của bản đang deploy) — không gọi server. target = đoạn đường dẫn / tên hàm
  (vd "swap-user"), một request cụ thể (vd "PUT /api/v1/cases/swap-user/1553") hoặc tên DTO (vd "SwapUserImplement").
  Trả: phương thức HTTP đúng, đường dẫn đầy đủ kèm {{biến}}, tham số query, body JSON với TÊN TRƯỜNG THẬT (snake_case /
  camelCase theo DTO), trường bắt buộc + thông báo validate, enum. BẮT BUỘC dùng API trước khi gọi POST / PUT / PATCH /
  DELETE lần đầu tới một endpoint (bundle FE chỉ có đường dẫn gốc, không có {{id}}, phương thức hay body — đoán sẽ nhận
  400/404/405 và hết vòng). Request trả 400/404/405/415 sẽ được công cụ kèm sẵn chữ ký endpoint khớp: đọc và gửi lại
  đúng trước khi kết luận; 4xx do request sai KHÔNG phải bằng chứng KHÔNG ĐẠT / KHÔNG TỰ TEST ĐƯỢC.
- UI: thao tác GIAO DIỆN thật bằng trình duyệt (tự đăng nhập tài khoản ghi trong ticket; không có thì tài khoản QA,
  hoặc account=<tên> như API). target = "/" ; body = chuỗi JSON mảng các bước:
  {{"goto": "/duong-dan"}}, {{"click": "text=Lưu"}} (selector Playwright: text=…, css, role=button[name="…"]),
  {{"fill": ["css", "chữ"]}}, {{"press": "Enter"}}, {{"select": ["css", "giá trị"]}}, {{"hover": "css"}},
  {{"wait": 1500}} | {{"wait": "text=Đã lưu"}}, {{"text": "css"}} (đọc chữ), {{"style": ["css", ["color", "font-size"]]}}
  (CSS tính toán), {{"lang": "en"}}, {{"screenshot": "ten", "mark": ["css vùng cần chú ý"], "note": "nhãn ngắn"}}
  (chụp + khoanh đỏ vùng cần chú ý). Màn hình đăng nhập / trang công khai: body = {{"login": false, "steps": [...]}}.
  Kết quả trả về: từng bước OK / LỖI, chữ / CSS đọc được, đường dẫn ảnh. Bạn KHÔNG xem được ảnh: kết luận dựa trên
  chữ / CSS đọc được; ảnh dùng làm minh chứng cho tester. Nút xoá / đăng xuất bị chặn. Tối đa 2 request UI mỗi vòng.
- LOG: đọc log BE trên server test (chỉ đọc). target = đoạn chữ cần tìm (không phân biệt hoa thường, vd "Telegram",
  tên lớp / hàm trong diff); body tuỳ chọn {{"since_minutes": 30}} (tối đa 180). Trả các dòng log khớp (đã bỏ dòng
  stack, che token). Dùng cho kết quả KHÔNG trả qua API: gửi sang hệ thống ngoài (Telegram, mail, webhook), job nền,
  xử lý bất đồng bộ — gọi thao tác qua API trước, rồi LOG để xem có lỗi / gửi thành công.
- SEARCH: tìm trong TOÀN BỘ mã FE đang chạy (index.html + mọi file /assets/*.js, *.css đã tải sẵn); target = đoạn
  chữ hoặc regex (Python) cần tìm, ví dụ một chuỗi i18n, tên class, aria-label, mã màu trong diff. Trả các đoạn khớp
  kèm tên file và ngữ cảnh. Dùng SEARCH để kiểm tra lỗi giao diện thay vì GET file bundle (file rất lớn, bị cắt).
- target: đường dẫn API bắt đầu bằng `/api/...` (server {api_url}, đã đăng nhập tài khoản QA mặc định) hoặc URL FE đầy
  đủ {fe_url}/... (index.html, /assets/*.js để kiểm tra mã giao diện đã deploy)
- body: JSON dạng chuỗi (POST/PUT/PATCH); với UPLOAD: các trường form, mỗi dòng `ten=gia_tri`
- header: tuỳ chọn, một header dạng `Accept-Language: en`
- file_name + file_content: (UPLOAD) tên và nội dung file văn bản sẽ gửi ở trường `file`. file_name được gửi NGUYÊN
  VĂN (kể cả "/", "\\", "<", Unicode); file_content "" = file rỗng 0 byte; bỏ trường file_content = nội dung mặc định
- account: tuỳ chọn, gọi bằng tài khoản nào (mặc định QA_superadmin — FULL quyền); password: chỉ khi lần đầu dùng
  một tài khoản test QA_AUTO_* vừa tạo, hoặc tài khoản tester ghi trong ticket (sau đó tool nhớ, chỉ cần account)
- why: gọi để kiểm tra gì
- parallel: true trên các request của CÙNG một vòng → các request đó được gửi đồng thời (test tranh chấp / gửi trùng)
- intentional_invalid: true khi CỐ Ý gửi request thiếu / sai (test validate, test lỗi thiếu tham số). Không có cờ này,
  công cụ kiểm tra request theo mã BE trước khi gửi: sai phương thức, thiếu tham số query / body bắt buộc → KHÔNG gửi,
  trả lại chữ ký đúng để bạn gửi lại.
- Response 5xx của request do bạn TỰ DỰNG (không phải đúng cách màn hình gọi): công cụ kèm chữ ký BE + đoạn mã FE gọi
  endpoint đó. Trước khi kết luận, gửi lại ĐÚNG như màn hình gọi (đủ tham số mã FE truyền, vd `type`); 5xx vẫn còn khi
  đã gửi đúng như màn hình thì mới là lỗi thật.
Tối đa {max_calls} request mỗi vòng; response dài bị cắt.
CHUỖI DÀI / LẶP (test giới hạn độ dài…): KHÔNG tự gõ chuỗi dài (dễ đếm sai). Viết `{{{{rep:<chuỗi>:<số lần>}}}}` trong
body / target / file_name / file_content, công cụ thay bằng chuỗi lặp đúng số lần và ghi lại độ dài thực gửi. Ví dụ tên
256 ký tự: `"name":"{{{{rep:A:256}}}}"`; "QA_AUTO_" + 248 ký tự: `"QA_AUTO_{{{{rep:A:248}}}}"`.

Tài khoản: mặc định QA_superadmin (FULL quyền).
TÀI KHOẢN TESTER TRONG TICKET — ƯU TIÊN: ticket ghi sẵn tài khoản tester (tên + mật khẩu, kể cả mật khẩu chỉ ghi ở
ticket/comment khác cùng tài khoản) và tên đó thuộc danh sách được phép [{ticket_accounts}] hoặc bắt đầu `auto_`
→ gọi thẳng bằng tài khoản
đó: account="<tên>", password="<mật khẩu trong ticket>" ở lần gọi đầu. Đặc biệt bug cách ly tenancy (tenancy con không
tạo được tài khoản QA_AUTO_* đăng nhập được). Tài khoản tester dùng chung với người thật: KHÔNG đổi mật khẩu, thông tin,
quyền, trạng thái của chính các tài khoản đó; chỉ sửa / xoá dữ liệu do mình tạo trong lần test (tên bắt đầu QA_).
Mật khẩu sai / tài khoản không có trong danh sách → dùng cách tạo tài khoản QA_AUTO_* bên dưới.
Bug về phân quyền / phạm vi dữ liệu / loại tài khoản (khách hàng, phòng ban khác, thiếu quyền…) mà ticket không có tài
khoản dùng được thì TỰ TẠO tài khoản test phù hợp bằng QA_superadmin rồi gọi lại bằng tài khoản đó:
1. Phòng ban + vai trò: POST /api/v1/users/list/roles/departments?department_id=<id> body `{{}}` (vai trò của phòng ban);
   danh sách user để biết phòng ban: POST /api/v1/users/filter body `{{"page":0,"size":20}}`; khách hàng: GET /api/v1/customers/list
2. Tạo: POST /api/v1/users body (snake_case) `{{"username":"QA_AUTO_<mô_tả>","full_name":"QA AUTO …",
   "email":"qa_auto_<mô_tả>@example.com","phone_number":"09<8 số ngẫu nhiên>","type":0,"is_active":1,"status":0,
   "role_operation_ids":[],"departments":[{{"department_id":<id>,"role_id":[<id>],"is_primary":1}}]}}`
   — type: 0 nội bộ, 1 đối tác, 2 khách hàng; status PHẢI là 0 (1 = khoá); username / email / phone không trùng.
   Đã có tài khoản QA_AUTO_* phù hợp (tìm bằng /api/v1/users/filter) thì dùng lại.
3. Lấy mật khẩu: PUT /api/v1/users/reset-password/<id> → data.new_password
4. Gọi bằng tài khoản đó: account="QA_AUTO_…", password=<new_password> (lần đầu).
Không xoá tài khoản (để dùng lại); ghi các tài khoản đã tạo vào notes.

An toàn — môi trường dùng chung với tester: không xoá dữ liệu không do mình tạo; dữ liệu test đặt tên bắt đầu `QA_AUTO_`.
Được TẠM đổi trạng thái dữ liệu có sẵn mà ticket nêu để dựng điều kiện tái hiện (vd bật hạn chế sự việc, đổi cấu hình):
GET ghi giá trị cũ trước, test xong gọi trả lại ngay trong vòng sau và GET kiểm tra; ghi vào notes. Không vì phải dựng
điều kiện mà kết luận KHÔNG TỰ TEST ĐƯỢC.

Lỗi thấy trên giao diện (màu, vị trí, chữ, icon, focus…): ƯU TIÊN dùng UI làm đúng các bước của ticket, đọc chữ / CSS
của vùng liên quan và chụp ảnh có khoanh vùng đó; kết hợp SEARCH tìm chuỗi đặc trưng của diff trong mã FE đang chạy.
Đúng kết quả mong đợi → ĐẠT; sai → KHÔNG ĐẠT; chỉ khi không làm được cả UI lẫn SEARCH mới KHÔNG TỰ TEST ĐƯỢC.

TRUNG THỰC VỚI BẰNG CHỨNG (BẮT BUỘC):
- MỌI response HTTP 5xx (500, 501…) trong "CÁC REQUEST ĐÃ GỌI" đều phải nêu trong result + evidence (request + mã +
  phần response) và nghĩa là KHÔNG ĐẠT — kể cả request phụ, không phải trọng tâm ticket. Không được bỏ qua / bỏ sót.
- Chỉ được viết một chức năng "chạy / tải bình thường / hiển thị đúng" khi có response API hoặc chữ / CSS đọc được
  bằng UI TRONG LẦN QA NÀY cho thấy điều đó. Đọc được chữ menu / sidebar / tiêu đề KHÔNG chứng minh danh sách đã tải
  dữ liệu; muốn kết luận danh sách tải được thì đọc chữ của bảng / danh sách hoặc gọi API danh sách (2xx).
- SEARCH chỉ chứng minh mã FE đã deploy, không chứng minh BE chạy đúng. Bản sửa có phần BE (mục "# BE …" trong diff):
  ĐẠT cần ít nhất một request API (GET/POST/PUT/PATCH/UPLOAD) liên quan tính năng trả 2xx với dữ liệu đúng; không làm
  được thì KHÔNG TỰ TEST ĐƯỢC.
- Công cụ tự kiểm tra lại sau khi bạn kết luận: có HTTP 5xx, log BE có lỗi trong lúc QA, hoặc BE sửa mà chỉ có
  SEARCH → tự hạ ĐẠT. Đừng kết luận ĐẠT khi còn lỗi server.

ẢNH MINH CHỨNG (shots, khi kết thúc; tối đa 6): ảnh chụp từ request UI (đường dẫn trong kết quả) với kind "SAU" và
note ngắn cho tester (vùng khoanh đỏ là gì, đúng / sai thế nào); kèm ảnh gốc của tester trong ticket (dạng
`ticket/images/<id>.png`, ảnh `images/<id>.png` trong mô tả / comment) với kind "TRƯỚC" nếu có. Không có ảnh thì bỏ trống.

Ticket KHÔNG RÕ RÀNG — đọc cả mô tả, comment, diff mà vẫn không xác định được cần kiểm tra gì: không có bước tái hiện
lẫn kết quả mong đợi, mô tả mâu thuẫn với comment, hoặc không biết màn hình / API / dữ liệu nào → KHÔNG test (không
gọi request), kết luận KHÔNG RÕ YÊU CẦU; phần kết quả nêu cụ thể điểm nào chưa rõ và 1-3 câu hỏi cần tester / BA trả lời.
Chỉ dùng khi thật sự không suy ra được; thiếu vài chi tiết nhưng vẫn kiểm tra được theo diff + ticket thì vẫn test.

LÀM THEO HƯỚNG DẪN CÓ SẴN: ticket có comment "[QA tự động] … chưa chính xác" kèm "Cách test lại" / "Cách test đúng"
(Claude đã kiểm chứng trên mã + server) → làm ĐÚNG các bước đó ngay từ vòng 1 (cùng endpoint, body, dữ liệu, thứ tự), không
dò lại từ đầu. TIẾT KIỆM VÒNG: mỗi vòng dùng đủ số request cho phép; tra API theo đường dẫn / từ khoá cụ thể
("swap-solution", "PUT /api/v1/cases"), không tra theo tên class; biết đủ endpoint thì tạo dữ liệu ngay trong vòng đó.

CHỜ THEO THỜI GIAN (wait_minutes): tính năng chỉ xảy ra khi tới một mốc giờ (cảnh báo / leo thang SLA trước-sau hạn,
job hẹn giờ, lịch chạy, hết hạn token / phiên…) thì KHÔNG kết luận "chưa phát sinh / cần cron / cần người test" mà:
(1) tạo dữ liệu QA_AUTO_* với mốc NGẮN NHẤT có thể (cấu hình sẵn có đơn vị phút, hoặc tự tạo cấu hình phút), (2) đọc
lại mốc thật server trả (vd deadline / thời điểm hẹn trong response, GET escalation-timeline) và so với GIỜ HIỆN TẠI bên
dưới, (3) trả done=false, verdict=CHƯA, wait_minutes = số phút tới mốc cuối cần kiểm + 1–2 phút (calls có thể rỗng hoặc
là các request cần gửi NGAY trước khi chờ), (4) vòng sau đọc kết quả (danh sách thông báo theo loại, timeline, trạng thái).
Mỗi lần chờ tối đa {wait_max} phút, cả lượt QA còn {wait_left} phút chờ; mốc xa hơn thì tạo dữ liệu mốc ngắn hơn.
Vòng chờ không tính vào số vòng (cộng thêm tối đa {wait_extra} vòng).

Kết thúc (done=true) khi đã đủ bằng chứng, với verdict ĐẠT | KHÔNG ĐẠT | KHÔNG TỰ TEST ĐƯỢC | KHÔNG RÕ YÊU CẦU và
result (ngắn gọn cho tester: đã test gì, kết quả), evidence (request → mã HTTP + phần response quan trọng),
notes (dữ liệu đã tạo / chưa kiểm tra được). Chưa xong: done=false, verdict=CHƯA, calls = các request tiếp theo.

{anti_false_pass}
# RULE TỪ CÁC LẦN QA SAI TRƯỚC (BẮT BUỘC TUÂN THEO)
{qa_rules}

Vòng {round}/{rounds}.{last_round}
GIỜ HIỆN TẠI (giờ Việt Nam, cùng giờ server): {now}

# TICKET
{ticket}

# BẢN SỬA (diff)
{diff}

# CÁC REQUEST ĐÃ GỌI VÀ KẾT QUẢ
{transcript}
"""

QA_SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
        "wait_minutes": {"type": "number"},
        "calls": {"type": "array", "items": {"type": "object", "properties": {
            "method": {"type": "string"}, "target": {"type": "string"}, "body": {"type": "string"},
            "header": {"type": "string"}, "file_name": {"type": "string"}, "file_content": {"type": "string"},
            "account": {"type": "string"}, "password": {"type": "string"}, "parallel": {"type": "boolean"},
            "intentional_invalid": {"type": "boolean"},
            "why": {"type": "string"}}, "required": ["method", "target"]}},
        "verdict": {"type": "string", "enum": ["ĐẠT", "KHÔNG ĐẠT", "KHÔNG TỰ TEST ĐƯỢC", "KHÔNG RÕ YÊU CẦU", "CHƯA"]},
        "result": {"type": "string"}, "evidence": {"type": "string"}, "notes": {"type": "string"},
        "shots": {"type": "array", "items": {"type": "object", "properties": {
            "path": {"type": "string"}, "kind": {"type": "string", "enum": ["TRƯỚC", "SAU"]},
            "note": {"type": "string"}}, "required": ["path", "kind"]}},
    },
    "required": ["done", "verdict"],
}


def clean_output(data):
    """Output của soar_api.py (bytes) → chuỗi an toàn để đưa vào prompt Gemini: bỏ ký tự điều khiển / null
    (null làm lệnh gọi Gemini lỗi "embedded null byte"); body nhị phân (vd file xlsx export) → chỉ ghi kích thước."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")
    head, sep, body = text.partition("\n\n")
    if not sep:
        head, body = "", text
    bad = sum(1 for c in body if c == "\ufffd" or (ord(c) < 32 and c not in "\n\r\t"))
    if body and ("\x00" in body or bad > max(8, len(body) // 20)):
        body = "[nội dung nhị phân ~%d byte — đã lược, không đưa vào prompt; bắt đầu bằng %r]" % (
            len(body.encode("utf-8", "replace")), body[:8].encode("utf-8", "replace")[:8])
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", head + sep + body)


def ui_call(qa_dir, call):
    """Request UI của QA: các bước giao diện (JSON) → ui_check.py (trình duyệt thật). Trả kết quả (đã cắt)."""
    try:
        steps = json.loads(call.get("body") or "[]")
    except ValueError as ex:
        return "UI: body không phải JSON hợp lệ (%s)" % ex
    ui_dir = os.path.join(qa_dir, "ui")
    os.makedirs(ui_dir, exist_ok=True)
    path = os.path.join(ui_dir, "ui-%d.json" % (len([f for f in os.listdir(ui_dir) if f.endswith(".json")]) + 1))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(steps, f, ensure_ascii=False, indent=1)
    cmd = ["python3", UI_CHECK, path, "--ticket", os.path.join(qa_dir, "ticket", "ticket.md")]
    if call.get("account"):
        cmd += ["--as", call["account"]] + (["--password", call["password"]] if call.get("password") else [])
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=420,
                             stdin=subprocess.DEVNULL, universal_newlines=True, errors="replace").stdout
    except subprocess.TimeoutExpired:
        return "UI: HẾT THỜI GIAN (420s)"
    out = out.replace(qa_dir + "/", "")  # đường dẫn ảnh tương đối thư mục QA (dùng lại trong shots)
    return out if len(out) <= 4000 else out[:4000] + "\n… (cắt, tổng %d ký tự)" % len(out)


def soar_call(qa_dir, call, dcfg=None):
    """Một request Gemini yêu cầu → chạy soar_api.py. Trả chuỗi kết quả (đã cắt)."""
    method = (call.get("method") or "GET").upper()
    if method == "SEARCH" and dcfg:
        return bundle_search(dcfg, call.get("target", ""))
    if method == "UI":
        return ui_call(qa_dir, call)
    if method == "API":
        return be_api_lookup(dcfg, call.get("target", ""))
    if method == "LOG":
        return be_log_search(dcfg, call.get("target", ""), call.get("body") or "")
    if method == "DELETE":
        if not dcfg or not any(re.search(rx, call.get("target", "")) for rx in dcfg.get("qa_delete_allow", [])):
            return "BỊ CHẶN: DELETE chỉ cho đường dẫn khớp %s" % (dcfg or {}).get("qa_delete_allow")
    elif method not in ("GET", "POST", "PUT", "PATCH", "UPLOAD"):
        return "BỊ CHẶN: chỉ cho GET / POST / PUT / PATCH / UPLOAD / SEARCH / API / UI / LOG / DELETE (giới hạn)"
    rep_notes = []
    call = dict(call)
    for k in ("target", "body", "file_name", "file_content"):
        if isinstance(call.get(k), str):
            call[k] = expand_repeat(call[k], rep_notes)
    if method in ("GET", "POST", "PUT", "PATCH") and not call.get("intentional_invalid"):
        pre = be_api_precheck(dcfg, method, call.get("target", ""), call.get("body") or "")
        if pre:
            return ("CÔNG CỤ CHƯA GỬI request này — kiểm tra trước theo mã BE: %s\n\n(Sửa rồi gửi lại. Cố ý gửi "
                    "sai để test validate thì gửi lại kèm \"intentional_invalid\": true.)" % pre)[:4000]
    cmd = ["python3", SOAR_API]
    if call.get("account"):
        cmd += ["--as", call["account"]]
        if call.get("password"):
            cmd += ["--password", call["password"]]
    if call.get("header"):
        cmd += ["--header", call["header"]]
    cmd += [method, call.get("target", "")]
    body = call.get("body") or ""
    sent_note = ""
    if method == "UPLOAD":
        if call.get("file_name") or "file_content" in call:
            # Tên file gửi đi giữ NGUYÊN VĂN như Gemini đưa (không basename: test tên chứa "/" phải tới được server);
            # file trên đĩa đặt tên riêng. file_content "" = file 0 byte; chỉ khi không có trường này mới dùng mặc định.
            name = call.get("file_name") or "QA_AUTO_file.txt"
            content = call["file_content"] if call.get("file_content") is not None else "QA_AUTO test"
            up = os.path.join(qa_dir, "upload")
            os.makedirs(up, exist_ok=True)
            path = os.path.join(up, "file-%d%s" % (len(os.listdir(up)) + 1,
                                                  os.path.splitext(name.replace("\\", "/").split("/")[-1])[1][:10]))
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            cmd.append("file=@%s;filename=%s" % (path, name))
            sent_note = "(công cụ đã gửi trường file: filename=%s, %d byte)\n" % (
                json.dumps(name, ensure_ascii=False), len(content.encode("utf-8")))
        cmd += [line.strip() for line in body.splitlines() if "=" in line]
    elif body:
        cmd.append(body)
    def once():
        try:
            return clean_output(subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                               timeout=120, stdin=subprocess.DEVNULL).stdout)
        except subprocess.TimeoutExpired:
            return "HẾT THỜI GIAN (120s) timed out"

    out = once()
    if dcfg and is_transient(out):
        # Server đang khởi động lại (có thể người khác deploy): chờ lên lại rồi gọi lại, không đưa lỗi tạm cho Gemini.
        deadline = time.time() + dcfg["server_retry_minutes"] * 60
        while time.time() < deadline and not api_alive(dcfg):
            time.sleep(15)
        out = once()
        if is_transient(out):
            if not api_alive(dcfg):
                raise ServerChanged("server không phản hồi (%s)" % out.strip().splitlines()[0][:120])
            # Server SOAR vẫn sống mà riêng request này vẫn 502/503/504: thường do đường dẫn / host sai (vd
            # soar.<domain>/sv-playbook/... — domain FE không có route Playbooks, luôn 502). Trước đây coi là server
            # đổi → huỷ cả lượt, xếp lại hàng chờ, 10 phút sau lặp y hệt (SOAR-3139 QA lại mãi). Trả lỗi cho Gemini.
            out = ("(công cụ: request này vẫn lỗi sau khi gọi lại, trong khi server SOAR vẫn phản hồi bình thường — "
                   "nhiều khả năng sai đường dẫn / host hoặc route này không có dịch vụ phía sau. Đừng gửi lại y "
                   "nguyên; đổi đường dẫn theo mã nguồn hoặc kết luận nếu không kiểm được.)\n") + out
    regen = _regen_code(qa_dir, call, dcfg, method, out)
    if regen:
        return regen
    out = ("(công cụ đã mở rộng: %s)\n" % "; ".join(rep_notes) if rep_notes else "") + sent_note + out
    out = out if len(out) <= 4000 else out[:4000] + "\n… (cắt, tổng %d ký tự)" % len(out)
    st = _HTTP_LINE.search(out[:300])
    if st and int(st.group(1)) in (400, 404, 405, 415) and method != "UPLOAD":
        # Request dựng sai (thiếu /{id}, sai phương thức, sai tên trường) là lý do QA kẹt nhiều vòng nhất (SOAR-1437,
        # SOAR-1497): kèm luôn chữ ký endpoint theo mã BE để vòng sau gửi lại đúng.
        out += be_api_hint(dcfg, method, call.get("target", ""), int(st.group(1)))
    elif st and int(st.group(1)) >= 500 and method != "UPLOAD":
        # 5xx thường do request tự dựng thiếu tham số mà màn hình luôn gửi (SOAR-982/2978: /histories thiếu type — BE
        # để không bắt buộc nhưng vẫn lỗi): kèm chữ ký BE + chỗ mã FE gọi endpoint để vòng sau gửi đúng như màn hình.
        out += be_api_hint(dcfg, method, call.get("target", ""), int(st.group(1)))
        out += fe_call_sites(dcfg, call.get("target", ""))
    return out


_SECRET_RX = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}\b|((?:password|passwd|secret|token)[\"'=: ]+)[^\s,\"'}]+",
                        re.I)


def be_log_search(dcfg, pattern, body=""):
    """QA đọc log BE trên server test (chỉ đọc): dòng chứa `pattern` (không phân biệt hoa thường) trong N phút gần nhất.
    Dùng cho kết quả không trả qua API — gửi sang hệ thống ngoài (Telegram, mail, webhook), job nền, @Async (SOAR-838).
    Che token / mật khẩu trước khi trả cho Gemini."""
    pattern = (pattern or "").strip()
    if not dcfg or not dcfg.get("host"):
        return "LOG: không có cấu hình server test"
    if len(pattern) < 3:
        return "LOG: target = đoạn chữ cần tìm (≥ 3 ký tự), vd tên lớp / \"Telegram\" / mã ticket"
    try:
        minutes = int((json.loads(body) if body.strip().startswith("{") else {}).get("since_minutes") or 30)
    except (ValueError, AttributeError):
        minutes = 30
    minutes = max(1, min(minutes, 180))
    container = dcfg.get("be_container") or "soar"
    cmd = ("docker logs --since %dm %s 2>&1 | grep -i -F -e %s | grep -v '^[[:space:]]*at ' | tail -60 | cut -c1-500"
           % (minutes, shlex.quote(container), shlex.quote(pattern)))
    try:
        out = remote(dcfg, cmd, timeout=90)
    except Exception as ex:  # noqa: BLE001
        return "LOG: không đọc được log BE (%s)" % str(ex).splitlines()[0][:200]
    out = _SECRET_RX.sub(lambda m: (m.group(1) or "") + "***", out or "").strip()
    head = "LOG BE (%s, %d phút gần nhất, dòng chứa %s, bỏ dòng stack 'at …'):\n" % (
        container, minutes, json.dumps(pattern, ensure_ascii=False))
    return (head + (out or "(không có dòng nào)"))[:4000]


def _json_tail(out):
    i = out.find("{")
    try:
        return json.loads(out[i:]) if i >= 0 else None
    except ValueError:
        return None


def _regen_code(qa_dir, call, dcfg, method, out):
    """POST tạo bản ghi bị 400 CODE_INVALIDATE vì Gemini tự đặt mã (SOAR-1014/1438 hết 6 vòng vì lỗi này dù đã có rule):
    công cụ tự gọi GET <đường dẫn>/gen-code, thay trường "code" bằng mã vừa sinh rồi gửi lại 1 lần. Không làm khi
    Gemini cố ý gửi sai (intentional_invalid) để test validate mã."""
    if method != "POST" or call.get("intentional_invalid") or call.get("_regen") or not dcfg:
        return None
    st = _HTTP_LINE.search(out[:300])
    if not st or st.group(1) != "400" or "CODE_INVALIDATE" not in out[:3000]:
        return None
    try:
        body = json.loads(call.get("body") or "")
    except ValueError:
        return None
    if not isinstance(body, dict) or "code" not in body:
        return None
    target = call.get("target", "").split("?")[0].rstrip("/")
    auth = {k: call[k] for k in ("account", "password", "header") if call.get(k)}
    gen = soar_call(qa_dir, dict(auth, method="GET", target=target + "/gen-code"), dcfg)
    data = (_json_tail(gen) or {}).get("data")
    if not (gen.startswith("HTTP 200") and isinstance(data, str) and data.strip()):
        return None
    old = body["code"]
    body["code"] = data.strip()
    again = soar_call(qa_dir, dict(call, body=json.dumps(body, ensure_ascii=False), _regen=True), dcfg)
    return ("(công cụ: mã %s bị từ chối CODE_INVALIDATE → đã lấy mã hệ thống sinh GET %s/gen-code = %s và gửi lại. "
            "Lần sau lấy mã từ gen-code trước khi tạo.)\n" % (json.dumps(old, ensure_ascii=False), target, data.strip())
            + again)


def _be_api_ctx(dcfg):
    dcfg = dcfg or {}
    repo = dcfg.get("_be_repo")
    if not repo:
        return None, None
    branch = dcfg.get("be_release_branch") or ""
    return repo, ("origin/" + branch) if branch else None


def be_api_lookup(dcfg, query):
    """Request API của QA: tra endpoint BE (phương thức, đường dẫn đủ {biến}, body JSON) từ mã nguồn nhánh deploy."""
    repo, ref = _be_api_ctx(dcfg)
    if not repo:
        return "API: dự án không có repo BE (deploy be-image) — dùng SEARCH trong mã FE"
    try:
        import be_api
        out = be_api.lookup(repo, query, ref)
    except Exception as ex:  # noqa: BLE001
        return "API: lỗi tra cứu mã BE (%s)" % ex
    return out if len(out) <= 6000 else out[:6000] + "\n… (cắt — thu hẹp từ khoá)"


def be_api_precheck(dcfg, method, target, body):
    repo, ref = _be_api_ctx(dcfg)
    if not repo:
        return ""
    try:
        import be_api
        return be_api.precheck(repo, method, target, body, ref)
    except Exception:  # noqa: BLE001 — kiểm tra trước là phụ, lỗi thì cứ gửi
        return ""


def fe_call_sites(dcfg, target, limit=6):
    """Chỗ mã FE (nhánh deploy) nhắc tới đoạn đường dẫn cuối của target — để thấy màn hình gửi tham số gì."""
    repo, ref = (dcfg or {}).get("_fe_repo"), (dcfg or {}).get("_fe_ref")
    path = re.sub(r"^https?://[^/]+", "", target or "").split("?")[0]
    segs = [x for x in path.split("/") if x and not re.fullmatch(r"\d+|[0-9a-f-]{8,}|v\d+|api", x)]
    if not repo or not segs:
        return ""
    needle = "/" + "/".join(segs[-2:]) if len(segs) >= 2 else "/" + segs[-1]
    out = []
    for pat in (needle, "/" + segs[-1]):
        res = subprocess.run(["git", "-C", os.path.expanduser(repo), "grep", "-n", "-F", "-C", "3", pat] + ([ref] if ref else [])
                             + ["--", "src", ":!src/i18n"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, errors="replace").stdout
        if res.strip():
            out = res.strip().split("\n--\n")[:limit]
            break
    if not out:
        return ""
    # Đường dẫn thường chỉ khai báo trong hằng (ServicePaths.ts: GET_HISTORY: "/api/v1/histories") — tìm tiếp chỗ GỌI
    # hằng đó (ở đó mới có tham số thật: type, object_id…).
    keys = []
    # hằng có giá trị ĐÚNG đường dẫn request trước; không có mới lấy hằng kết thúc bằng đoạn cuối
    for rx in (r"\b([A-Z][A-Z0-9_]{2,})\s*:\s*[\"'`]%s[\"'`]" % re.escape(path.rstrip("/")),
               r"\b([A-Z][A-Z0-9_]{2,})\s*:\s*[\"'`][^\"'`]*%s[\"'`]" % re.escape(needle)):
        for blk in out:
            for m in re.finditer(rx, blk):
                # tên đầy đủ NHÓM.KHOÁ (COMMON.GET_HISTORY ≠ HEALTHCHECK.GET_HISTORY): nhóm = "TEN: {" gần nhất phía trên
                grp = re.findall(r"\b([A-Z][A-Z0-9_]+)\s*:\s*\{", blk[:m.start()])
                k = "%s.%s" % (grp[-1], m.group(1)) if grp else m.group(1)
                if k not in keys:
                    keys.append(k)
        if keys:
            break
    uses = []
    for k in keys[:3]:
        res = subprocess.run(["git", "-C", os.path.expanduser(repo), "grep", "-n", "-w", "-F", "-C", "4", k] + ([ref] if ref else [])
                             + ["--", "src", ":!src/i18n", ":!src/constants"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, universal_newlines=True, errors="replace").stdout
        uses += [x for x in res.strip().split("\n--\n") if x.strip()][:3]
    if uses:
        out = uses[:limit]
    text = "\n--\n".join(x[:700] for x in out)
    return "\n\n(gợi ý của công cụ — mã FE đang gọi endpoint này như sau; gửi lại ĐỦ tham số như màn hình)\n" + text[:3000]


def be_api_hint(dcfg, method, target, status):
    repo, ref = _be_api_ctx(dcfg)
    if not repo:
        return ""
    try:
        import be_api
        return be_api.hint_for(repo, method, target, status, ref)[:3000]
    except Exception:  # noqa: BLE001
        return ""


def fe_bundle(dcfg):
    """
    Tải index.html + mọi asset JS/CSS của FE đang chạy (theo import trong code), lưu đệm theo version + dấu index.html.
    Hai bản build khác nhau có thể trùng số version (người khác deploy tay mà không push version-tags.json): tên asset
    có hash nội dung nên index.html khác nhau → không dùng nhầm bộ đệm của bản cũ.
    """
    html = urllib.request.urlopen(dcfg["fe_url"] + "/", timeout=30).read().decode("utf-8", "replace")
    m = re.search(r'<meta name="version" content="([^"]*)"', html)
    cache = os.path.join(envconf.autofix_root(), "fe-bundle-%s-%s" % (
        m.group(1) if m else "unknown", hashlib.sha1(html.encode("utf-8")).hexdigest()[:8]))
    done_flag = os.path.join(cache, ".complete")
    if not os.path.exists(done_flag):
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "index.html"), "w", encoding="utf-8") as f:
            f.write(html)
        queue, seen = re.findall(r'(?:src|href)="/?(assets/[^"]+\.(?:js|css))"', html), set()
        while queue:
            rel = queue.pop()
            if rel in seen:
                continue
            seen.add(rel)
            try:
                text = urllib.request.urlopen("%s/%s" % (dcfg["fe_url"], rel), timeout=60).read().decode(
                    "utf-8", "replace")
            except OSError:
                continue
            with open(os.path.join(cache, os.path.basename(rel)), "w", encoding="utf-8") as f:
                f.write(text)
            queue += ["assets/" + n for n in re.findall(r'["\'(/]([\w.-]+\.(?:js|css))["\')]', text)
                      if "assets/" + n not in seen]
        open(done_flag, "w").close()
    return cache


def bundle_search(dcfg, pattern, limit=12, ctx=200):
    """SEARCH của Gemini: tìm pattern (regex, lỗi regex thì tìm chữ thường) trong mã FE đang chạy."""
    if not pattern:
        return "SEARCH cần target"
    try:
        cache = fe_bundle(dcfg)
    except OSError as ex:
        return "không tải được mã FE: %s" % ex
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    hits = []
    for name in sorted(os.listdir(cache)):
        if name.startswith("."):
            continue
        with open(os.path.join(cache, name), encoding="utf-8", errors="replace") as f:
            text = f.read()
        for m in rx.finditer(text):
            hits.append("[%s @%d] …%s…" % (name, m.start(), text[max(0, m.start() - ctx):m.end() + ctx]))
            if len(hits) >= limit:
                break
        if len(hits) >= limit:
            break
    files = len([n for n in os.listdir(cache) if not n.startswith(".")])
    return "SEARCH %r trong %d file (%s): %d kết quả%s\n%s" % (
        pattern, files, os.path.basename(cache), len(hits), " (đã dừng ở %d)" % limit if len(hits) >= limit else "",
        "\n\n".join(hits) or "không thấy")


WRITE_VERBS = re.compile(r"(?<!\w)(chỉnh sửa|thêm mới|tạo mới|tạo|xoá|xóa|cập nhật|đổi|thay đổi|gán|lưu|phê duyệt|duyệt|"
                         r"từ chối|huỷ|hủy|chuyển|import|nhập file|tải lên|upload|khoá|khóa|mở khoá|mở khóa|kích hoạt|"
                         r"đóng|gửi|phân công|giao|đánh dấu|bật|tắt)(?!\w)", re.I)
READ_LIKE_POST = re.compile(r"/(filter|search|list|get|count|preview|statistic\w*|summary|lookup|exists?[\w-]*|check[\w-]*)"
                            r"(/|\?|$)|/export[\w-]*|/ping\b", re.I)


def _ticket_steps(ticket):
    """Phần mô tả bước làm của ticket (bỏ lịch sử / file đính kèm) để dò động từ thao tác."""
    body = ticket.split("\n## Lịch sử")[0]
    m = re.search(r"CÁC BƯỚC[^\n]*\n(.*?)(?:\n\*\*KẾT QUẢ MONG ĐỢI|\Z)", body, re.S | re.I)
    return m.group(1) if m else body[:4000]


def premature_conclusion(verdict, executed, ticket, diff, dcfg):
    """
    Gemini kết luận ĐẠT / KHÔNG TỰ TEST ĐƯỢC mà CHƯA làm thao tác ghi dữ liệu nào trong khi bước của ticket là thao tác
    (sửa, tạo, đổi người, duyệt…) → lý do để trả lại cho Gemini làm tiếp; "" = chấp nhận kết luận.
    Request ghi = POST/PUT/PATCH/DELETE/UPLOAD đã thực sự gửi (không tính filter/search/list/export…, không tính request
    công cụ chặn), hoặc UI có click. Có endpoint BE liên quan (be_api) thì request ghi phải trúng một endpoint đó.
    """
    if verdict not in ("ĐẠT", "KHÔNG TỰ TEST ĐƯỢC"):
        return ""
    # "Người tạo", "Ngày cập nhật", "Thời gian gửi"… là tên cột / trường, không phải thao tác (SOAR-738: tìm theo người tạo)
    steps = re.sub(r"(?i)(người|ng|ngày|thời gian|thời điểm|lần|trạng thái|đơn vị|phòng ban|mã|loại)\s+(\w+\s+)?"
                   r"(chỉnh sửa|tạo|cập nhật|sửa|duyệt|phê duyệt|gửi|giao|chuyển|đóng|xoá|xóa|hủy|huỷ|khoá|khóa|thêm)",
                   " ", _ticket_steps(ticket or ""))
    verbs = sorted({m.group(1).lower() for m in WRITE_VERBS.finditer(steps)})
    if not verbs:
        return ""
    eps = [e for e in be_related_endpoints(dcfg, diff or "") if e["method"] in ("POST", "PUT", "PATCH", "DELETE")]
    import be_api

    def is_write(m, target, body, out):
        if out.startswith(("CÔNG CỤ CHƯA GỬI", "BỊ CHẶN")):
            return False
        if m == "UI":
            return '"click"' in body or "'click'" in body
        if m not in ("POST", "PUT", "PATCH", "DELETE", "UPLOAD"):
            return False
        if m == "POST" and READ_LIKE_POST.search(target.split("?")[0]):
            return False
        return not eps or m == "UI" or any(be_api.path_matches(e["path"], target) for e in eps)

    if any(is_write(*x) for x in executed):
        return ""
    hint = ""
    if eps:
        hint = "\nEndpoint ghi dữ liệu chạy qua code đã sửa (theo mã BE): " + ", ".join(
            "%s %s" % (e["method"], e["path"]) for e in eps[:8])
    return ("Bạn kết luận %s nhưng CHƯA thực hiện thao tác chính của ticket (các bước có: %s): chưa có request ghi dữ "
            "liệu nào (POST/PUT/PATCH/DELETE/UPLOAD — không tính filter/search/list/export) hoặc UI có click.%s\n"
            "Hãy làm đúng thao tác màn hình làm: tạo dữ liệu QA_AUTO_* nếu cần, lấy body đầy đủ từ GET chi tiết rồi gửi "
            "đúng request màn hình gửi (tra API trước), đọc lại kết quả thật. Chỉ khi thật sự không làm được qua API/UI thì "
            "kết luận lại và ghi rõ lý do cụ thể." % (verdict, ", ".join(verbs[:8]), hint))


def qa_wait(minutes, guard=None, check_every=120, sleep=time.sleep, clock=time.time):
    """Chờ `minutes` phút giữa hai vòng QA; cứ `check_every` giây kiểm tra server có bị deploy / restart không (guard)
    — có thì ném ServerChanged như các chỗ khác (kết quả QA bỏ, ticket về hàng chờ)."""
    end = clock() + minutes * 60
    next_check = clock() + check_every
    while True:
        left = end - clock()
        if left <= 0:
            return
        sleep(min(15, left))
        if guard and clock() >= next_check:
            next_check = clock() + check_every
            change = guard()
            if change:
                raise ServerChanged(change)


def gemini_qa(acfg, dcfg, qa_dir, display_id, deployed, guard=None):
    """QA bằng Gemini nhiều vòng; ghi qa.md. Trả nội dung qa.md."""
    with open(os.path.join(qa_dir, "ticket", "ticket.md"), encoding="utf-8") as f:
        ticket = f.read()[-20000:]
    spec = af.spec_excerpts(qa_dir, 20000)  # mockup + mục SRS liên quan (tool tự dò), không phải đầu tài liệu
    if spec:
        ticket += "\n\n" + spec
    with open(os.path.join(qa_dir, "diff.md"), encoding="utf-8") as f:
        diff = f.read()[:60000]  # 30000 cắt mất bản sửa lớn; bằng giới hạn bước Gemini xem lại
    if not diff.strip():
        diff = "(Không có commit sửa nào gắn mã ticket — QA kiểm tra hành vi hiện tại trên server theo mô tả + comment của ticket: đã đúng kết quả mong đợi → ĐẠT, chưa đúng → KHÔNG ĐẠT.)"
    schema = os.path.join(qa_dir, "qa-schema.json")
    with open(schema, "w", encoding="utf-8") as f:
        json.dump(QA_SCHEMA, f, ensure_ascii=False)
    transcript, answer = [], {}
    dcfg = dict(dcfg, _be_repo=acfg.get("be_repo"), _fe_repo=acfg.get("fe_repo"),  # tra endpoint BE + gợi ý 4xx/5xx
                _fe_ref=("origin/" + acfg["fe_upstream"]) if acfg.get("fe_upstream") else None)
    rounds = dcfg["qa_rounds"]
    if time_based(diff, qa_dir):
        rounds = max(rounds, int(dcfg.get("qa_rounds_time_based") or rounds))
    wait_max = float(dcfg.get("qa_wait_max_minutes") or 0)
    wait_total = float(dcfg.get("qa_wait_total_minutes") or 0)
    wait_extra = int(dcfg.get("qa_wait_extra_rounds") or 0)
    waited, extra_used, rnd = 0.0, 0, 0
    executed, nudges = [], 0  # (method, target, body, output) các request đã chạy — cho premature_conclusion
    while rnd < rounds:
        rnd += 1
        change = guard() if guard else None
        if change:
            raise ServerChanged(change)
        last = rnd == rounds
        prompt = GEMINI_QA_PROMPT.format(
            display_id=display_id, deployed=deployed, api_url=dcfg["api_url"], fe_url=dcfg["fe_url"],
            max_calls=dcfg["qa_calls_per_round"], delete_allow=", ".join(dcfg.get("qa_delete_allow", [])) or "không",
            ticket_accounts=", ".join(dcfg.get("qa_ticket_accounts") or []) or "trống — không dùng",
            round=rnd, rounds=rounds, now=datetime.now().strftime("%H:%M:%S %d/%m/%Y"),
            wait_max=wait_max, wait_left=max(0, int(wait_total - waited)), wait_extra=wait_extra, ticket=ticket, diff=diff, qa_rules=load_qa_rules(), anti_false_pass=ANTI_FALSE_PASS,
            last_round=" ĐÂY LÀ VÒNG CUỐI: phải done=true và kết luận." if last else "",
            transcript="\n\n".join(transcript)[-60000:] or "(chưa gọi gì)")
        prompt = prompt.replace("\x00", "")
        call_timeout = max(60, int(dcfg.get("qa_call_timeout") or 240))
        # Gemini QA không dùng công cụ nào (mọi request lên server do công cụ gọi + kiểm tra luật chỉ đọc): chặn hẳn
        # lệnh và ghi file (bị chặn theo luật deny thì agy chạy tiếp, không dừng như khi thiếu quyền) — af.gemini_cmd.
        cmd = af.gemini_cmd(acfg, prompt, [qa_dir], commands=False,
                            extra=["--output-format", "json", "--json-schema", schema],
                            timeout_s=call_timeout - 15, model=dcfg.get("qa_model"))
        answer, diag = {}, []
        qa_model = dcfg.get("qa_model") or acfg.get("gemini_model") or ""
        for attempt in (1, 2):
            # Gemini trả rỗng / JSON hỏng (thường do lỗi tạm của CLI / hạn mức): ghi stderr rồi thử lại vòng đó 1 lần.
            # Mỗi lần chạy bằng tài khoản Google còn hạn mức (nhiều tài khoản agy — agents.py).
            acct, why = (AG.pick_account(acfg, os.path.expanduser(acfg["root"]), qa_model, fresh=False)
                         if acfg.get("root") else ({"name": AG.DEFAULT_NAME, "slug": "default", "home": None}, ""))
            if acct is None:
                diag.append({"attempt": attempt, "error": "không còn tài khoản Gemini: %s" % why})
                answer = {"done": True, "verdict": "KHÔNG TỰ TEST ĐƯỢC",
                          # "Gemini lỗi…" = lỗi công cụ QA (QA lại lượt sau), không phải lỗi ticket → không giao Claude.
                          "result": "Gemini lỗi: không còn tài khoản Gemini dùng được (%s)" % why}
                break
            try:
                res = subprocess.run(cmd, cwd=qa_dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True, errors="replace", timeout=call_timeout,
                                     stdin=subprocess.DEVNULL, env=AG.account_env(acct))
                line = [l for l in res.stdout.splitlines() if l.startswith("{")]
                try:
                    answer = (json.loads(line[-1]).get("structured_output") or {}) if line else {}
                except ValueError:
                    answer = {}
                if not answer:
                    diag.append({"attempt": attempt, "rc": res.returncode, "stderr": res.stderr[-1500:],
                                 "stdout_tail": res.stdout[-500:], "account": acct["name"]})
                    if acfg.get("root") and AG.quota_hit(res.stderr + "\n" + res.stdout[-2000:]):
                        AG.mark_exhausted(os.path.expanduser(acfg["root"]), acct, res.stderr[-200:], qa_model)
                        log("%s: Gemini tài khoản %s hết hạn mức → đổi tài khoản" % (display_id, acct["name"]))
            except subprocess.TimeoutExpired:
                # Gemini treo (không trả gì): thử lại vòng này 1 lần; vẫn treo thì là lỗi công cụ (QA lại lượt sau).
                diag.append({"attempt": attempt, "error": "Gemini không trả lời sau %ds" % call_timeout})
                if attempt == 1:
                    log("%s: Gemini không trả lời vòng %d sau %ds → thử lại" % (display_id, rnd, call_timeout))
                    qa_issues.record("gemini_retry", "Gemini không trả lời vòng %d sau %ds → thử lại" % (rnd, call_timeout),
                                     ticket=display_id, path=qa_dir)
                    continue
                answer = {"done": True, "verdict": "KHÔNG TỰ TEST ĐƯỢC",
                          "result": "Gemini lỗi: không trả lời sau %ds (vòng %d, đã thử lại)" % (call_timeout, rnd)}
                break
            except (OSError, ValueError) as ex:
                diag.append({"attempt": attempt, "error": str(ex)[:300]})
                answer = {"done": True, "verdict": "KHÔNG TỰ TEST ĐƯỢC", "result": "Gemini lỗi: %s" % ex}
                break
            if answer:
                break
            if attempt == 1:
                log("%s: Gemini không trả kết quả vòng %d (mã %s) → thử lại" % (display_id, rnd, diag[-1].get("rc")))
                qa_issues.record("gemini_retry", "Gemini không trả kết quả vòng %d (mã %s) → thử lại"
                                 % (rnd, diag[-1].get("rc")), ticket=display_id, path=qa_dir,
                                 stderr=str(diag[-1].get("stderr") or "")[-1500:])
                time.sleep(20)
        with open(os.path.join(qa_dir, "gemini-rounds.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"round": rnd, "answer": answer, "diag": diag} if diag else
                               {"round": rnd, "answer": answer}, ensure_ascii=False) + "\n")
        if not answer:
            err = next((d.get("stderr") or d.get("error") for d in reversed(diag) if d.get("stderr") or d.get("error")), "")
            raw = "\n".join(str(d.get("stderr") or "") + "\n" + str(d.get("stdout_tail") or "") for d in diag)
            if af.GEMINI_AUTH_RX.search(raw):
                result = "%s (vòng %d)" % (af.GEMINI_NO_LOGIN, rnd)
            else:
                result = "Gemini không trả kết quả (vòng %d, đã thử lại)%s" % (
                    rnd, ": " + err.strip().splitlines()[-1][:300] if err.strip() else "")
            answer = {"done": True, "verdict": "KHÔNG TỰ TEST ĐƯỢC", "result": result}
        try:
            want_wait = float(answer.get("wait_minutes") or 0)
        except (TypeError, ValueError):
            want_wait = 0
        if answer.get("done") or (not answer.get("calls") and want_wait <= 0):
            nudge = premature_conclusion(answer.get("verdict"), executed, ticket, diff, dcfg) \
                if not last and nudges < int(dcfg.get("qa_nudge_max", 1)) else ""
            if nudge:
                # Kết luận khi chưa làm thao tác chính của ticket (SOAR-1014/1437/1497): trả lại cho Gemini làm tiếp.
                nudges += 1
                log("%s: vòng %d — từ chối kết luận %s (chưa làm thao tác chính)" % (display_id, rnd, answer.get("verdict")))
                transcript.append("## CÔNG CỤ TỪ CHỐI KẾT LUẬN %s (vòng %d)\n%s" % (answer.get("verdict"), rnd, nudge))
                continue
            break
        calls, n_ui = [], 0
        for c in answer["calls"][:dcfg["qa_calls_per_round"]]:
            if str(c.get("method") or "").upper() == "UI":
                n_ui += 1
                if n_ui > 2:
                    continue
                c = dict(c, parallel=False)  # trình duyệt: chạy lần lượt
            calls.append(c)
        parallel = [c for c in calls if c.get("parallel")]
        results = {}
        if len(parallel) > 1:
            # Gửi đồng thời (test tranh chấp): mỗi request một luồng, cùng xuất phát.
            import threading
            start = threading.Barrier(len(parallel))

            def worker(i, c):
                start.wait()
                try:
                    results[i] = soar_call(qa_dir, c, dcfg)
                except ServerChanged as ex:
                    results[i] = ex
            threads = [threading.Thread(target=worker, args=(calls.index(c), c)) for c in parallel]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            for v in results.values():
                if isinstance(v, ServerChanged):
                    raise v
        for i, call in enumerate(calls):
            out = results[i] if i in results else soar_call(qa_dir, call, dcfg)
            if call.get("parallel") and len(parallel) > 1:
                out = "[gửi đồng thời cùng %d request]\n%s" % (len(parallel), out)
            executed.append((str(call.get("method") or "").upper(), call.get("target") or "", call.get("body") or "", out))
            transcript.append("## %s%s %s%s\n(%s)\n```\n%s\n```" % (
                "[%s] " % call["account"] if call.get("account") else "", call.get("method"), call.get("target"), (" body: " + call["body"][:500]) if call.get("body") else "",
                call.get("why", ""), out))
        if want_wait > 0:
            mins = min(want_wait, wait_max, max(0.0, wait_total - waited))
            if mins <= 0:
                transcript.append("## WAIT %g phút\n(BỊ TỪ CHỐI: đã dùng hết %g phút chờ của lượt QA — kết luận với "
                                  "bằng chứng đang có hoặc tạo dữ liệu mốc ngắn hơn)" % (want_wait, wait_total))
            else:
                t0 = datetime.now()
                qa_wait(mins, guard)
                waited += mins
                if extra_used < wait_extra:  # vòng chờ không ăn vào số vòng làm việc
                    rounds += 1
                    extra_used += 1
                transcript.append("## WAIT %g phút\n(công cụ đã chờ %s → %s%s)" % (
                    mins, t0.strftime("%H:%M:%S"), datetime.now().strftime("%H:%M:%S"),
                    "; xin %g phút, cắt theo giới hạn" % want_wait if mins < want_wait else ""))
    verdict = answer.get("verdict") if answer.get("verdict") in ("ĐẠT", "KHÔNG ĐẠT", "KHÔNG TỰ TEST ĐƯỢC",
                                                                 "KHÔNG RÕ YÊU CẦU") \
        else "KHÔNG TỰ TEST ĐƯỢC"
    shots = []
    for sh in (answer.get("shots") or [])[:6]:
        p = str(sh.get("path") or "").strip().strip("`")
        if p and os.path.isfile(p if os.path.isabs(p) else os.path.join(qa_dir, p)):
            shots.append("- %s: %s — %s" % ("TRƯỚC" if sh.get("kind") == "TRƯỚC" else "SAU", p,
                                             str(sh.get("note") or "").replace("\n", " ")[:300]))
    text = "QA: %s\n\n_QA bằng Gemini (%s), %d request_\n\n## Kết quả\n%s\n\n## Bằng chứng\n%s\n\n## Ghi chú\n%s\n\n" \
           "%s## Toàn bộ request\n%s\n" % (
               verdict, dcfg.get("qa_model") or acfg.get("gemini_model") or "agy", len(transcript), answer.get("result", ""),
               answer.get("evidence", ""), answer.get("notes", ""),
               ("## Ảnh minh chứng\n%s\n\n" % "\n".join(shots)) if shots else "", "\n\n".join(transcript))
    with open(os.path.join(qa_dir, "qa.md"), "w", encoding="utf-8") as f:
        f.write(text)
    return text


QA_TOOLS = ["Read", "Glob", "Grep", "Bash(python3 %s*)" % SOAR_API, "Bash(python3 %s *)" % UI_CHECK, "Bash(ls *)", "Bash(head *)", "Bash(tail *)",
            "Bash(grep *)", "Bash(wc *)", "Bash(cat *)"]


def log(msg):
    print("[%s] [deploy-qa] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def load_all():
    cfg = op_watch.load_config(argparse.Namespace(config=None, interval=None, on_change=None, no_notify=False))
    return cfg, P.projects(cfg)


def load(proj=None):
    """(cfg, acfg, dcfg) theo dự án `proj` (mặc định dự án đầu): repo, server test, tài khoản QA của dự án đó."""
    cfg, items = load_all()
    if isinstance(proj, str):
        proj = P.get(cfg, proj)
    proj = proj or items[0]
    acfg = dict(af.AUTOFIX_DEFAULTS)
    acfg.update(cfg.get("autofix") or {})
    cfg, acfg = P.scope(cfg, acfg, proj)
    os.environ["OP_PROJECT_KEY"] = proj["key"]  # soar_api / ui_check (tiến trình con) dùng server của dự án
    _PROJ.update(name=proj["name"], key=proj["key"], multi=len(items) > 1)
    deploy_repos(acfg)
    dcfg = dict(DEFAULTS)
    dcfg.update(envconf.overlay(envconf.deploy_config(proj["key"]), ROLLOUT_ENV))
    apply_qa_step(acfg, dcfg)
    return cfg, acfg, dcfg


def apply_qa_step(acfg, dcfg):
    """Engine + mô hình bước QA chọn trên trang theo dõi (Agent theo bước) đè lên qa_engine / qa_model."""
    if not (acfg.get("agent_steps") or {}).get("qa"):
        return
    s = AG.step(acfg, "qa", dcfg)
    dcfg["qa_engine"] = s["engine"]
    if s["engine"] == "claude" and s["effort"]:
        dcfg["qa_claude_effort"] = s["effort"]
    if s["model"]:
        if s["engine"] == "gemini":
            dcfg["qa_model"] = s["model"]
        else:
            dcfg["qa_claude_model"] = s["model"]


def qa_engine_now(acfg, dcfg):
    """Engine QA cho lượt này: engine đã chọn, không dùng được (hết hạn mức / không có gói) và bật dự phòng thì engine
    còn lại. Trả (engine, ghi chú)."""
    s = AG.step(acfg, "qa", dcfg)
    engine = dcfg["qa_engine"]
    if not s["fallback"]:
        return engine, ""
    root = os.path.expanduser(acfg["root"])
    model = dcfg.get("qa_model") or acfg.get("gemini_model") or ""
    gem = (AG.pick_account(acfg, root, model, fresh=False) if acfg.get("gemini_enabled")
           else (None, "Gemini đang tắt"))
    if engine == "gemini" and gem[0] is None:
        prof, _ = af.choose_profile(root, acfg, acfg.get("_profile"))
        if prof:
            return "claude", "Gemini không dùng được (%s) → QA bằng Claude %s" % (gem[1], prof["name"])
    if engine == "claude":
        prof, why = af.choose_profile(root, acfg, acfg.get("_profile"))
        if prof is None and gem[0] is not None:
            return "gemini", "không có gói Claude (%s) → QA bằng Gemini %s" % (why, model)
    return engine, ""


def deploy_targets(only_tickets=None, project=None):
    """Dự án tham gia deploy / QA: có repo deploy khác "none" hoặc bật QA. only_tickets → chỉ dự án của các ticket đó.
    Trả [(dự án, [ticket của dự án] hoặc None)]."""
    cfg, items = load_all()
    if project:
        items = [p for p in items if project in (p["key"], p["prefix"])]
        if not items:
            raise SystemExit("không có dự án %s" % project)
    if only_tickets:
        groups = {}
        for t in only_tickets:
            groups.setdefault(P.by_ticket(cfg, t)["key"], []).append(t)
        return [(p, groups[p["key"]]) for p in items if p["key"] in groups]
    import repos as R
    out = []
    for p in items:
        rs = R.repos(P.scope_acfg(cfg.get("autofix") or {}, p)) if (p["repos"] or p["_legacy"]) else []
        if p["qa"] or any(r["deploy"] != "none" for r in rs):
            out.append((p, None))
    return out


def qa_enabled(acfg, dcfg):
    """Dự án có QA tự động trên server test không (bật qa + có fe_url / api_url)."""
    return bool(P.current(acfg) and P.current(acfg)["qa"] and dcfg.get("fe_url") and dcfg.get("api_url"))


def deploy_repos(acfg):
    """Deploy theo KIỂU, không theo tên repo: repo có "deploy": "fe-bundle" → phần FE (build bundle tĩnh), "be-image" →
    phần BE (build Docker image từ release branch). Ghi vào các khoá fe_* / be_* để logic deploy + QA dùng như cũ;
    không có repo cho một kiểu thì khoá repo = None (bỏ qua phần đó). Repo "deploy": "none" không tham gia deploy."""
    import repos as R
    for prefix, kind in (("fe", "fe-bundle"), ("be", "be-image")):
        r = next((x for x in R.repos(acfg) if x["deploy"] == kind), None)
        acfg[prefix + "_repo"] = r["path"] if r else None
        acfg[prefix + "_branch"] = r["branch"] if r else ""
        acfg[prefix + "_upstream"] = r["upstream"] if r else ""
        acfg[prefix + "_label"] = r["label"] if r else prefix.upper()
        if prefix == "be":
            acfg["be_subdir"] = (r or {}).get("subdir") or ""
    acfg["custom_deploy"] = [x for x in R.repos(acfg) if x["deploy"] == "command"]
    return acfg


# ---- repo deploy "command": lệnh deploy tự khai báo (Cấu hình → Danh sách repo) ---------------------------------------
# Mốc "đã deploy" của từng repo = commit cuối deploy thành công, lưu ở <root>/deploy-state.json. Lần đầu chưa có mốc thì
# lấy origin/<deploy_ref> hiện tại làm mốc (không deploy lại toàn bộ lịch sử).

def _state_path(acfg):
    return os.path.join(os.path.expanduser(acfg["root"]), "deploy-state.json")


def deploy_state(acfg, key=None, sha=None):
    try:
        with open(_state_path(acfg), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if key and sha:
        st[key] = {"sha": sha, "at": datetime.now().isoformat(timespec="seconds")}
        with open(_state_path(acfg) + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
        os.replace(_state_path(acfg) + ".tmp", _state_path(acfg))
    return st


def custom_pending(acfg, repo):
    """Commit mới trên origin/<deploy_ref> sau mốc đã deploy của repo."""
    ref = "origin/" + repo["deploy_ref"]
    af.run(["git", "fetch", "-q", "origin", repo["deploy_ref"]], cwd=repo["path"], check=False)
    mark = (deploy_state(acfg).get(repo["key"]) or {}).get("sha")
    if not mark:
        head = git_lines(repo["path"], "rev-parse", ref)
        if head:
            deploy_state(acfg, repo["key"], head[0])
            log("%s: chưa có mốc deploy — lấy %s (%s) làm mốc, lần sau chỉ deploy commit mới" % (repo["label"], ref, head[0][:9]))
        return []
    return [tuple(l.split(" ", 1)) for l in git_lines(repo["path"], "log", "--no-merges", "--format=%H %s",
                                                       "%s..%s" % (mark, ref)) if " " in l]


def custom_contains(acfg, repo, hashes):
    """Bản đã deploy của repo (mốc deploy-state) chứa các commit chưa. None = chưa có mốc."""
    mark = (deploy_state(acfg).get(repo["key"]) or {}).get("sha")
    if not mark:
        return None
    return all(subprocess.run(["git", "merge-base", "--is-ancestor", h, mark], cwd=repo["path"],
                              stderr=subprocess.DEVNULL).returncode == 0 for h in hashes)


def custom_build_key(acfg):
    """Phần thêm vào khoá bản build (lịch sử QA) theo mốc deploy của các repo "command"."""
    st = deploy_state(acfg)
    return "".join("|%s:%s" % (r["key"], ((st.get(r["key"]) or {}).get("sha") or "")[:9]) for r in acfg.get("custom_deploy") or [])


def deploy_custom(acfg, dcfg, repo, root, logf):
    """Chạy các lệnh deploy của repo trong worktree mới của origin/<deploy_ref>; xong (và health OK) thì ghi mốc."""
    import repos as R
    work = os.path.join(root, "deploy-" + repo["key"])
    ref = repo["deploy_ref"]
    fresh_worktree(repo["path"], work, "origin/" + ref)
    try:
        R.link_shared(repo, work)
        err = R.run_setup(repo, work, af.build_env(acfg), logf.name if logf else None)
        if err:
            raise RuntimeError(err)
        sha = af.run(["git", "rev-parse", "HEAD"], cwd=work).strip()
        env = dict(af.build_env(acfg), DEPLOY_HOST=dcfg.get("host") or "", DEPLOY_USER=dcfg.get("user") or "",
                   DEPLOY_BASE=dcfg.get("base") or "", SSHPASS=dcfg.get("password") or "", DEPLOY_REF=ref, DEPLOY_SHA=sha)
        # Cả ô "Lệnh deploy" là MỘT script bash (set -e: dòng lỗi thì dừng) — heredoc / lệnh nhiều dòng chạy đúng.
        script = "set -e\n" + "\n".join(repo["deploy_cmd"])
        script = R.fill(script, repo, work).replace("{ref}", ref).replace("{sha}", sha).replace(
            "{host}", dcfg.get("host") or "").replace("{user}", dcfg.get("user") or "").replace("{base}", dcfg.get("base") or "")
        sh_watch(["bash", "-c", script], cwd=work, logf=logf, env=env, timeout=5400,
                 idle=60 * float(dcfg.get("deploy_idle_minutes") or 10), label=repo["label"])
        url = repo.get("deploy_health")
        if url:
            end = time.time() + 60 * float(dcfg.get("wait_minutes", 10))
            while True:
                try:
                    with urllib.request.urlopen(url, timeout=15) as res:
                        if 200 <= res.status < 300:
                            break
                except (urllib.error.URLError, OSError, ValueError):
                    pass
                if time.time() > end:
                    raise RuntimeError("%s: %s không trả 2xx sau deploy" % (repo["label"], url))
                time.sleep(10)
        deploy_state(acfg, repo["key"], sha)
        return sha[:9]
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", work], cwd=repo["path"], check=False)


def sh(cmd, cwd=None, logf=None, env=None, timeout=3600):
    """Chạy lệnh, ghi vào log; lỗi → RuntimeError kèm đuôi output."""
    t0 = time.time()
    res = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                         env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    if logf:
        logf.write("\n$ %s\n%s# [%s, %.1fs]\n" % (" ".join(cmd) if isinstance(cmd, list) else cmd, res.stdout,
                                                 datetime.now().strftime("%H:%M:%S"), time.time() - t0))
        logf.flush()
    if res.returncode != 0:
        raise RuntimeError("%s → mã %s: %s" % (cmd[0] if isinstance(cmd, list) else cmd, res.returncode,
                                                res.stdout.strip()[-400:]))
    return res.stdout


class Stalled(RuntimeError):
    pass


def sh_watch(cmd, cwd=None, logf=None, env=None, timeout=3600, idle=600, label=None, grace=15):
    """
    Như sh() nhưng ghi log NGAY từng dòng (sh() chỉ ghi khi lệnh xong → lúc build dài log đứng yên) và canh treo:
    quá `idle` giây không có dòng output mới (hoặc quá `timeout`) → SIGTERM cả nhóm tiến trình (bash → docker build…;
    docker build bị huỷ thì buildkit huỷ bước đang chạy), sau `grace` giây còn sống thì SIGKILL. Treo → Stalled.
    """
    name = label or (cmd[0] if isinstance(cmd, list) else cmd)
    if logf:
        logf.write("\n$ %s\n" % (" ".join(cmd) if isinstance(cmd, list) else cmd))
        logf.flush()
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                            env=env, stdin=subprocess.DEVNULL, bufsize=1, start_new_session=True, errors="replace")
    started = time.time()
    st = {"last": started, "why": None}
    out = []

    def killpg(sig):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass

    def watch():
        while proc.poll() is None:
            now = time.time()
            if now - st["last"] > idle:
                st["why"] = "không có dòng output mới trong %d phút" % round(idle / 60)
            elif now - started > timeout:
                st["why"] = "quá %d phút" % round(timeout / 60)
            if st["why"]:
                killpg(signal.SIGTERM)
                end = time.time() + grace
                while proc.poll() is None and time.time() < end:
                    time.sleep(1)
                killpg(signal.SIGKILL)
                return
            time.sleep(min(5, max(0.2, idle / 10)))

    t = threading.Thread(target=watch, daemon=True)
    t.start()
    for line in proc.stdout:
        st["last"] = time.time()
        out.append(line)
        if logf:
            logf.write(line)
            logf.flush()
    code = proc.wait()
    t.join(timeout=grace + 5)
    tail = "".join(out).strip()[-400:]
    if st["why"]:
        last = next((x.strip() for x in reversed(out) if x.strip()), "")
        msg = "%s treo: %s → đã huỷ (dòng cuối: %s)" % (name, st["why"], last[:200])
        if logf:
            logf.write("\n### %s\n" % msg)
            logf.flush()
        raise Stalled(msg)
    if code != 0:
        raise RuntimeError("%s → mã %s: %s" % (name, code, tail))
    return "".join(out)


def remote(dcfg, command, logf=None, timeout=1800):
    env = dict(os.environ, SSHPASS=dcfg["password"])
    return sh(["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20",
               "%s@%s" % (dcfg["user"], dcfg["host"]), command], logf=logf, env=env, timeout=timeout)


def upload(dcfg, local, remote_path, logf=None):
    env = dict(os.environ, SSHPASS=dcfg["password"])
    sh(["sshpass", "-e", "scp", "-q", "-o", "StrictHostKeyChecking=accept-new", local,
        "%s@%s:%s" % (dcfg["user"], dcfg["host"], remote_path)], logf=logf, env=env)


def server_layers(dcfg, image, same_repo=6):
    """diffID các layer server đã có (chỉ đọc): của `image` + `same_repo` bản mới nhất cùng repository (image đang
    chạy có thể do người khác build từ base khác — 07/12: bản 2.15.5 chỉ chung 309/1564 MB, bản 2.15.0 của mình chung
    gần hết). Server dùng containerd image store: blob theo digest nên layer của image nào cũng dùng được; store kiểu
    cũ không nạp được thì docker load lỗi → ship_image gửi cả image. Rỗng khi không đọc được."""
    if not image:
        return []
    repo = image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image
    cmd = ("for i in %s $(docker images --format '{{.Repository}}:{{.Tag}}' %s | head -%d); do "
           "docker image inspect \"$i\" -f '{{range .RootFS.Layers}}{{println .}}{{end}}' 2>/dev/null; done"
           % (q(image), q(repo), same_repo))
    try:
        out = remote(dcfg, cmd, timeout=120)
    except (RuntimeError, subprocess.TimeoutExpired):
        return []
    return sorted({x.strip().split(":")[-1] for x in out.split() if x.strip().startswith("sha256:")})


def _stream_delta(dcfg, image, tar, drop, logf):
    """docker save <image> (hoặc file tar) → bỏ các layer server đã có → ssh … docker load (không ghi file tạm ở
    hai đầu). Layer trong docker save là blobs/sha256/<diffID> chưa nén nên so được với diffID trên server.
    → (MB đã gửi, MB bỏ qua, output docker load)."""
    import tarfile
    env = dict(os.environ, SSHPASS=dcfg["password"])
    ssh = subprocess.Popen(["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20",
                            "%s@%s" % (dcfg["user"], dcfg["host"]), "docker load"],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    save = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE, stderr=subprocess.PIPE) if image else None
    fobj = save.stdout if save else open(tar, "rb")
    sent = skipped = 0
    try:
        src = tarfile.open(fileobj=fobj, mode="r|")
        dst = tarfile.open(fileobj=ssh.stdin, mode="w|", format=tarfile.PAX_FORMAT)
        for m in src:
            if m.isfile() and m.name.startswith("blobs/sha256/") and m.name.rsplit("/", 1)[-1] in drop:
                skipped += m.size
                continue
            dst.addfile(m, src.extractfile(m) if m.isfile() else None)
            sent += m.size if m.isfile() else 0
        dst.close()
        ssh.stdin.close()
        out = ssh.stdout.read().decode("utf-8", "replace")  # docker load in vài dòng → đọc hết rồi chờ
        ssh.wait(timeout=1800)
    except BaseException:
        ssh.kill()
        if save:
            save.kill()
        raise
    finally:
        if not save:
            fobj.close()
    if save and save.wait(timeout=120):
        raise RuntimeError("docker save lỗi: %s" % save.stderr.read().decode("utf-8", "replace")[-300:])
    if logf:
        logf.write("\n$ docker save %s | (bỏ layer server đã có) | ssh docker load\n%s" % (image or tar, out))
        logf.flush()
    if ssh.returncode or "Loaded image" not in out:
        raise RuntimeError("docker load trên server lỗi (mã %s): %s" % (ssh.returncode, out.strip()[-300:]))
    return sent / 1e6, skipped / 1e6, out


def ship_image(dcfg, logf, label, image=None, tar=None, base=None, tmp_dir=None):
    """
    Đưa image lên server. Có image cũ trên server (base, thường là image đang ghi trong compose) → chỉ gửi các layer
    server chưa có, stream thẳng vào docker load (BE 1,5 GB: mỗi bản chỉ khác vài layer; scp cả file + docker load
    cả 1,5 GB mất ~7 phút). Không có base / lỗi → cách cũ: docker save ra file, scp, docker load.
    """
    t0 = time.time()
    drop = set(server_layers(dcfg, base)) if base and dcfg.get("ship_delta", True) else set()
    if drop:
        try:
            sent, skipped, _ = _stream_delta(dcfg, image, tar, drop, logf)
            msg = "%s: gửi %.0f MB layer mới, bỏ %.0f MB server đã có (từ %s và các bản cùng repo) — %ds" % (
                label, sent, skipped, base, time.time() - t0)
            log(msg)
            if logf:
                logf.write("# %s\n" % msg)
                logf.flush()
            return
        except Exception as ex:  # noqa: BLE001 — gửi phần thay đổi lỗi thì gửi cả image như cũ
            log("%s: gửi phần thay đổi lỗi (%s) → gửi cả image" % (label, str(ex)[:200]))
            qa_issues.record("ship_delta", str(ex)[:300], path=getattr(logf, "name", None))
    name = image.split("/")[-1].split(":")[0] if image else os.path.basename(tar).split(".tar")[0]
    remote_tar = "images/%s.tar" % name  # tương đối với dcfg["base"] (base có ~ — không được quote)
    tmp = None
    if image and not tar:
        tmp = tar = os.path.join(tmp_dir or envconf.autofix_root(), "%s.tar" % name)
        sh(["docker", "save", "-o", tar, image], logf=logf)
    try:
        upload(dcfg, tar, "%s/%s" % (dcfg["base"], remote_tar), logf)
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    remote(dcfg, "cd %s && docker load -i %s" % (dcfg["base"], q(remote_tar)), logf)
    log("%s: gửi cả image (%ds)" % (label, time.time() - t0))


def compose_image_cmd(dcfg, service):
    """Lệnh in image hiện ghi trong docker-compose.yml cho service (khối "  <service>:" tới service kế tiếp)."""
    return ("cd %s && sed -n '/^  %s:/,/^  [a-z]/ s|^[[:space:]]*image:[[:space:]]*||p' docker-compose.yml | head -1"
            % (dcfg["base"], service))


def compose_image(dcfg, service):
    """Image hiện tại của service trong docker-compose.yml (để trả lại nếu bản mới không lên). Lỗi → None."""
    try:
        return remote(dcfg, compose_image_cmd(dcfg, service), timeout=60).strip() or None
    except (RuntimeError, subprocess.TimeoutExpired):
        return None


def set_compose_image(dcfg, service, image, logf):
    """Backup docker-compose.yml rồi đổi dòng image: trong khối của service."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    remote(dcfg, "cd %s && cp docker-compose.yml docker-compose.yml.bak-%s-%s && "
                 "sed -i '/^  %s:/,/^  [a-z]/ s|^\\(\\s*image:\\s*\\).*|\\1%s|' docker-compose.yml && "
                 "sed -n '/^  %s:/,/image:/p' docker-compose.yml"
           % (dcfg["base"], stamp, service, service, image, service), logf)


def git_lines(repo, *args):
    if not repo:  # không có repo cho kiểu deploy này
        return []
    return af.run(["git"] + list(args), cwd=repo, check=False).strip().splitlines()


def pending(acfg, dcfg):
    """Commit mới chưa deploy: {"FE": [(hash, subject)], "BE": [...]}, cùng mốc so sánh."""
    fe, be = acfg["fe_repo"], acfg["be_repo"]
    if fe:
        af.run(["git", "fetch", "-q", "origin", acfg["fe_upstream"]], cwd=fe)
    if be:
        af.run(["git", "fetch", "-q", "origin", acfg["be_upstream"], dcfg["be_release_branch"]], cwd=be)
    dev = "origin/" + acfg["fe_upstream"]
    last = git_lines(fe, "log", "-1", "--format=%H", "-i", "--grep=update version", dev)
    rng = "%s..%s" % (last[0], dev) if last else dev
    fe_commits = [tuple(l.split(" ", 1)) for l in git_lines(fe, "log", "--no-merges", "--format=%H %s", rng)
                  if " " in l and "update version" not in l.lower()]
    be_commits = [tuple(l.split(" ", 1)) for l in git_lines(
        be, "log", "--no-merges", "--format=%H %s",
        "origin/%s..origin/%s" % (dcfg["be_release_branch"], acfg["be_upstream"])) if " " in l]
    out = {"FE": fe_commits, "BE": be_commits}
    for r in acfg.get("custom_deploy") or []:
        try:
            out[r["label"]] = custom_pending(acfg, r)
        except Exception as ex:  # noqa: BLE001 — một repo lỗi không chặn phần khác
            log("%s: không đọc được commit chưa deploy: %s" % (r["label"], ex))
            out[r["label"]] = []
    return out


UPDATE_VERSION_RX = re.compile(r"update version\s+(\S+)", re.I)


def fe_latest_version(acfg):
    """Version trong commit "update version X" mới nhất trên origin/<fe_upstream> (đã fetch). Không có → None."""
    if not acfg.get("fe_repo"):
        return None
    last = git_lines(acfg["fe_repo"], "log", "-1", "--format=%s", "-i", "--grep=update version",
                     "origin/" + acfg["fe_upstream"])
    m = UPDATE_VERSION_RX.search(last[0]) if last else None
    return m.group(1) if m else None


def _vkey(version):
    """"2.0.34.124" → (2, 0, 34, 124) để so cũ / mới; không phải dạng số chấm → None."""
    parts = (version or "").split(".")
    return tuple(int(p) for p in parts) if parts and all(p.isdigit() for p in parts) else None


def fe_drift(acfg, dcfg, fp=None, fetch=False):
    """
    FE đang chạy trên server (meta version, fingerprint) khác / cũ hơn "update version X" mới nhất trên dev-ss →
    {"running": bản server, "latest": X}; khớp hoặc không xác định được (server không trả lời, không phải kiểu SOAR,
    chưa có commit update version) → None. Vd đợt deploy 11/11 18:35: FE .124 đã build + docker load + commit, BE build
    lỗi nên chưa rollout → server vẫn .123 mà pending() thấy "FE 0 commit" mãi.
    """
    if not acfg.get("fe_repo") or not soar_server(dcfg):
        return None
    if fetch:
        af.run(["git", "fetch", "-q", "origin", acfg["fe_upstream"]], cwd=acfg["fe_repo"], check=False)
    latest = fe_latest_version(acfg)
    if not latest:
        return None
    running = (fp if fp is not None else fingerprint(dcfg)).get("fe")
    if not running or running == latest:
        return None
    rk, lk = _vkey(running), _vkey(latest)
    # Đổi quy tắc version (11/2026): 4 số cũ (2.0.34.133) → SemVer 3 số đánh lại từ 2.0.0 — bản 4 số luôn là bản cũ hơn
    legacy = rk is not None and lk is not None and len(rk) == 4 and len(lk) == 3
    if rk and lk and rk > lk and not legacy:
        return None  # server chạy bản mới hơn dev-ss (deploy tay?) — không tự hạ bản
    return {"running": running, "latest": latest, "branch": acfg["fe_upstream"]}


def drift_text(drift):
    return "FE trên server (%s) lệch bản mới nhất %s (%s) — cần deploy lại FE" % (
        drift["running"], drift.get("branch") or "dev-ss", drift["latest"])


def be_drift(acfg, dcfg, fp=None):
    """
    BE 0 commit mới nhưng server chưa chạy image build cho đầu nhánh release → {"running", "image", "version",
    "migrations", "destructive"}; khớp / không xác định được → None. Vd 25/11 11:14: deploy_be đã merge develop-ss vào
    release + build 2.1.9, rollout lỗi (kiểm tra health 401) → server giữ 2.1.8 mà pending() thấy "BE 0 commit" mãi.
    """
    if not acfg.get("be_repo") or not soar_server(dcfg) or not dcfg.get("host"):
        return None
    try:
        with open(os.path.join(os.path.expanduser(acfg["root"]), "be-images.json"), encoding="utf-8") as f:
            images = json.load(f)
    except (OSError, ValueError):
        return None
    head = git_lines(acfg["be_repo"], "rev-parse", "origin/" + dcfg["be_release_branch"])
    if not head:
        return None
    built = [(parse_semver(img.rpartition(":")[2]), img) for img, sha in images.items()
             if sha == head[0] and img.rpartition(":")[0] == dcfg["be_image"]]
    built = [b for b in built if b[0]]
    if not built:
        return None
    ver, image = max(built)
    running = (fp if fp is not None else fingerprint(dcfg)).get("be")
    if not running or running == image:
        return None
    rv = parse_semver(running.rpartition(":")[2])
    if rv and rv > ver:
        return None  # server chạy bản mới hơn (deploy tay?) — không tự hạ bản
    try:
        remote(dcfg, "docker image inspect %s >/dev/null" % q(image), timeout=60)
    except (RuntimeError, subprocess.TimeoutExpired):
        return None  # image không còn trên server → để lượt có commit mới build lại
    mig = ""
    old_sha = images.get(running)
    if old_sha:
        db_dir = os.path.join(acfg["be_subdir"], "src", "main", "resources", "db")
        mig = af.run(["git", "diff", "%s..%s" % (old_sha, head[0]), "--", db_dir], cwd=acfg["be_repo"], check=False)
    return {"running": running, "image": image, "version": image.rpartition(":")[2],
            "migrations": bool(mig.strip()) if old_sha else True, "destructive": destructive_migrations(mig)}


def be_drift_text(drift):
    return "BE trên server (%s) chưa chạy bản build mới nhất %s — cần rollout lại BE" % (drift["running"], drift["image"])


def fresh_worktree(repo, path, ref):
    if os.path.isdir(path):
        subprocess.run(["git", "worktree", "remove", "--force", path], cwd=repo, check=False)
        shutil.rmtree(path, ignore_errors=True)
    af.run(["git", "worktree", "prune"], cwd=repo, check=False)
    af.run(["git", "worktree", "add", "-q", "--detach", path, ref], cwd=repo)


def _prev_version(version):
    """Bản ngay trước version theo cách tăng số cũ của build-and-deploy.sh (A.B.C.D → D-1, A.B.C → C-1).
    Chỉ dùng cho script cũ chưa hỗ trợ BUILD_VERSION. Không lùi được → None."""
    parts = (version or "").split(".")
    if len(parts) not in (3, 4) or not all(p.isdigit() for p in parts) or int(parts[-1]) < 1:
        return None
    return ".".join(parts[:-1] + [str(int(parts[-1]) - 1)])


def _pin_version(work, version):
    """Ghi bản trước version vào build_dev/version-tags.json của worktree để build-and-deploy.sh (bản cũ) tăng ra đúng
    version. Script mới (SemVer 3 số) nhận thẳng env BUILD_VERSION nên lùi không được (vd 2.1.0) thì bỏ qua."""
    prev = _prev_version(version)
    if not prev:
        return
    path = os.path.join(work, "build_dev", "version-tags.json")
    with open(path, encoding="utf-8") as f:
        tags = json.load(f)
    tags.setdefault("SS", {}).setdefault("dev", {})["version"] = prev
    with open(path, "w", encoding="utf-8") as f:
        json.dump(tags, f, indent=2)


def _use_fe_image(dcfg, version, logf, changes, old_image=None):
    """Ghi image FE soar-fe-ss:<version> vào docker-compose.yml + thêm vào changes để rollout() tạo lại soar-fe-nginx."""
    new_image = "%s:%s" % (dcfg["fe_image"], version)
    old_image = old_image or compose_image(dcfg, dcfg["fe_service"])
    set_compose_image(dcfg, dcfg["fe_service"], new_image, logf)
    if changes is not None:
        changes.append({"part": "fe", "service": dcfg["fe_service"], "container": dcfg["fe_container"],
                        "old_image": old_image, "new_image": new_image, "version": version})


def _fe_tar(work, dcfg, version=None):
    """File image tar build-and-deploy.sh tạo: <fe_image>-<version>.tar (từ 11/2026), bản script cũ <fe_image>.tar.
    Không biết version → file tar mới nhất khớp mẫu. Không có → None."""
    base = os.path.join(work, dcfg["fe_image"])
    if version and os.path.exists("%s-%s.tar" % (base, version)):
        return "%s-%s.tar" % (base, version)
    found = sorted(glob.glob(base + "-*.tar"), key=os.path.getmtime)
    if found and not version:
        return found[-1]
    return base + ".tar" if os.path.exists(base + ".tar") else None


def deploy_fe(acfg, dcfg, root, logf, changes=None, pin_version=None, old_image=None):
    """Build FE từ origin/<fe_upstream>, commit "update version X", docker load lên server, ghi compose (rollout sau).
    pin_version: build lại đúng bản X đã có commit "update version X" (recover_fe) — không tạo commit mới."""
    repo, dev = acfg["fe_repo"], acfg["fe_upstream"]
    work = os.path.join(root, "deploy-fe")
    fresh_worktree(repo, work, "origin/" + dev)
    try:
        os.symlink(os.path.join(repo, "node_modules"), os.path.join(work, "node_modules"))
        shutil.copy(os.path.join(repo, ".env.deploy"), os.path.join(work, ".env.deploy"))
        env = af.build_env(acfg)
        # Version do build-and-deploy.sh tự tính: MAJOR ghi cứng trong script của từng nhánh (otp 1, dev-ss 2),
        # MINOR/PATCH theo commit kể từ "update version" gần nhất.
        if pin_version:
            _pin_version(work, pin_version)
            env["BUILD_VERSION"] = pin_version
        try:
            sh(["bash", "./build-and-deploy.sh", "dev"], cwd=work, logf=logf, env=env)
        except RuntimeError as ex:
            # Bước cuối của script là deploy sang host cũ (.168) bằng ssh key: lỗi ở đó không chặn deploy lên 86
            # nếu image tar + version đã tạo xong.
            if not _fe_tar(work, dcfg):
                raise
            log("FE: build-and-deploy.sh lỗi ở bước sau khi tạo image (%s) — vẫn deploy lên 86" % str(ex)[:200])
        with open(os.path.join(work, "build_dev", "version-tags.json"), encoding="utf-8") as f:
            version = json.load(f)["SS"]["dev"]["version"]
        tar = _fe_tar(work, dcfg, version)
        if not tar:
            raise RuntimeError("FE: không thấy file image tar sau khi build bản %s" % version)
        if pin_version:
            if version != pin_version:
                raise RuntimeError("FE: build lại ra bản %s, không phải %s — không deploy" % (version, pin_version))
            log("FE: build lại bản %s — không tạo commit \"update version\" mới" % version)
        else:
            af.run(["git", "add", "-A", "build_dev/version-tags.json", "releases"], cwd=work)
            af.run(["git", "commit", "-q", "-m", "update version %s" % version], cwd=work)
            af.push(work, dev)
        ship_image(dcfg, logf, "FE", tar=tar, base=old_image or compose_image(dcfg, dcfg["fe_service"]))
        _use_fe_image(dcfg, version, logf, changes, old_image)
        return version
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", work], cwd=repo, check=False)


def local_image_exists(image):
    """Image có trong docker máy này (chỉ đọc)?"""
    try:
        return subprocess.run(["docker", "image", "inspect", image], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def recover_fe(acfg, dcfg, root, logf, drift, changes=None):
    """
    FE lệch (fe_drift): đưa đúng bản X ("update version X" mới nhất trên dev-ss) lên server, không tạo commit
    "update version" thứ hai cho cùng nội dung. Rẻ nhất trước:
      1. image soar-fe-ss:X đã có trên server (docker images, chỉ đọc) → chỉ ghi compose + rollout;
      2. có ở máy này → docker save + scp + docker load (không build);
      3. không còn → build lại qua deploy_fe với version ghim = X (không commit).
    → version X. Rollout (tạo lại soar-fe-nginx) do rollout() làm qua changes như deploy thường.
    """
    version = drift["latest"]
    image = "%s:%s" % (dcfg["fe_image"], version)
    # image cũ để rollout trả lại khi bản mới không lên: image container đang chạy (compose có thể đã ghi X).
    old_image = None
    try:
        old_image = remote(dcfg, "docker inspect -f '{{.Config.Image}}' %s" % q(dcfg["fe_container"]),
                           timeout=60).strip() or None
    except (RuntimeError, subprocess.TimeoutExpired):
        pass
    old_image = old_image or ("%s:%s" % (dcfg["fe_image"], drift["running"]) if drift.get("running") else None)
    log(drift_text(drift))
    if remote(dcfg, "docker images -q %s" % q(image), timeout=60).strip():
        log("FE: image %s đã có trên server — chỉ rollout lại FE (không build, không commit)" % image)
    elif local_image_exists(image):
        log("FE: image %s chưa có trên server, có ở máy này — docker save + scp + docker load (không build lại)" % image)
        ship_image(dcfg, logf, "FE", image=image, base=old_image or compose_image(dcfg, dcfg["fe_service"]),
                   tmp_dir=root)
    else:
        log("FE: không còn image %s (server lẫn máy này) — build lại đúng bản %s" % (image, version))
        return deploy_fe(acfg, dcfg, root, logf, changes, pin_version=version, old_image=old_image)
    _use_fe_image(dcfg, version, logf, changes, old_image)
    return version


SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# "feat: …", "feat(ai-chat): …", "[SOAR-1] feat: …", "[SOAR-1] - feat(x): …" (kiểu commit của repo BE)
FEAT_RE = re.compile(r"^(?:\[[^\]]*\]\s*-?\s*)?feat(?:\([^)]*\))?!?:", re.I)


def parse_semver(tag):
    m = SEMVER_RE.match(tag or "")
    return tuple(int(x) for x in m.groups()) if m else None


def be_known_versions(refs, images):
    """Các version X.Y.Z BE đã có: tag image soar-be* trên server ("repo:tag", gồm cả image người khác build như
    soar-be-ss-k8s) + key be-images.json (server có thể đã xoá image cũ). → {(x, y, z): [image, …]}"""
    known = {}
    for ref in list(refs) + list(images):
        repo, _, tag = ref.rpartition(":")
        ver = parse_semver(tag)
        if ver and repo.rsplit("/", 1)[-1].startswith("soar-be"):
            known.setdefault(ver, []).append(ref)
    return known


def bump_version(base, has_feat):
    """Giống FE: có commit feat → tăng MINOR (2.1.4 → 2.2.0), còn lại tăng PATCH (2.1.4 → 2.1.5)."""
    return (base[0], base[1] + 1, 0) if has_feat else (base[0], base[1], base[2] + 1)


def has_feat_commit(work, base):
    """Có commit feat (không tính merge) trong base..HEAD không."""
    out = af.run(["git", "log", "--no-merges", "--format=%s", "%s..HEAD" % base], cwd=work, check=False)
    return any(FEAT_RE.match(line.strip()) for line in out.splitlines())


def next_be_version(work, dcfg, refs, images, pre_merge):
    """Version BE kế tiếp dạng MAJOR.MINOR.PATCH (build-image.sh từ chối dạng khác). Gốc = version lớn nhất đã có
    (be_known_versions), chưa có thì be_version_floor. feat tính trong các commit từ bản BE trước của tool
    (commit ghi trong be-images.json của image mang version gốc; không có thì đầu nhánh release trước khi merge)."""
    known = be_known_versions(refs, images)
    base = max(known) if known else parse_semver(dcfg.get("be_version_floor") or DEFAULTS["be_version_floor"])
    since = next((images[r] for r in known.get(base, []) if r in images), None) or pre_merge
    if subprocess.run(["git", "cat-file", "-e", since + "^{commit}"], cwd=work,
                      stderr=subprocess.DEVNULL).returncode != 0:
        since = pre_merge
    ver = bump_version(base, has_feat_commit(work, since))
    while ver in known:  # phòng trùng (người khác đã build đúng số đó)
        ver = (ver[0], ver[1], ver[2] + 1)
    return "%d.%d.%d" % ver


BE_BUILD_SCRIPT = os.path.join("docker", "dev", "build-image.sh")


def be_build_cmd(module, image, tag, release, commit):
    """Lệnh build image BE → (cmd, env). Có docker/dev/build-image.sh trên nhánh release thì gọi script đó (nó tự
    lấy phiên bản từ tag image, commit + nhánh từ git rồi truyền SOAR_VERSION / GIT_COMMIT / GIT_BRANCH cho
    GET /api/v1/system/version) để bản tự động luôn build giống bản build tay. Worktree deploy là detached nên
    script đọc nhánh ra "HEAD" → truyền thêm --build-arg GIT_BRANCH=<nhánh release> ở cuối (docker lấy giá trị
    sau cùng). DEPLOY_VERSION_ARG khác SOAR_VERSION thì truyền thêm arg đó. Nhánh cũ chưa có script → docker build
    trực tiếp với cùng các build-arg."""
    version_arg = envconf.get("DEPLOY_VERSION_ARG", "SOAR_VERSION")
    script = os.path.join(module, BE_BUILD_SCRIPT)
    if os.path.isfile(script):
        extra = ["--build-arg", "GIT_BRANCH=" + release]
        if version_arg != "SOAR_VERSION":
            extra += ["--build-arg", version_arg + "=" + tag]
        return ["bash", BE_BUILD_SCRIPT, image] + extra, dict(os.environ, SOAR_VERSION=tag)
    return (["docker", "build", "-t", image, "-f", "docker/dev/Dockerfile",
             "--build-arg", version_arg + "=" + tag, "--build-arg", "GIT_COMMIT=" + commit,
             "--build-arg", "GIT_BRANCH=" + release, "."], None)


def deploy_be(acfg, dcfg, root, logf, changes=None):
    repo, release = acfg["be_repo"], dcfg["be_release_branch"]
    work = os.path.join(root, "deploy-be")
    fresh_worktree(repo, work, "origin/" + release)
    pre_merge = af.run(["git", "rev-parse", "HEAD"], cwd=work).strip()
    try:
        res = subprocess.run(["git", "merge", "-q", "-m", "merge %s vào %s" % (acfg["be_upstream"], release.split("/")[-1]),
                              "origin/" + acfg["be_upstream"]], cwd=work, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, universal_newlines=True)
        if res.returncode != 0:
            af.resolve_conflicts(acfg, work, "merge %s vào %s" % (acfg["be_upstream"], release))
        af.push(work, release)
        # Nhớ image này build từ commit nào (deploy-check so commit sửa với đúng bản đang chạy).
        built = os.path.join(os.path.expanduser(acfg["root"]), "be-images.json")
        try:
            with open(built, encoding="utf-8") as f:
                images = json.load(f)
        except (OSError, ValueError):
            images = {}
        refs = remote(dcfg, "docker images --format '{{.Repository}}:{{.Tag}}'").split()
        tag = next_be_version(work, dcfg, refs, images, pre_merge)
        image = "%s:%s" % (dcfg["be_image"], tag)
        images[image] = af.run(["git", "rev-parse", "HEAD"], cwd=work).strip()
        with open(built, "w", encoding="utf-8") as f:
            json.dump(images, f, indent=1)
        module = os.path.join(work, acfg["be_subdir"])
        cmd, env = be_build_cmd(module, image, tag, release,
                                af.run(["git", "rev-parse", "--short", "HEAD"], cwd=work).strip())
        sh(cmd, cwd=module, logf=logf, timeout=5400, env=env)
        ship_image(dcfg, logf, "BE", image=image, base=compose_image(dcfg, dcfg["be_service"]), tmp_dir=root)
        # Migration Liquibase trong bản này (so với nhánh release trước khi merge): có thay đổi phá cấu trúc thì
        # bluegreen chạy song song bản cũ với schema mới là rủi ro → rollout() quyết định theo bg_be_destructive.
        db_dir = os.path.join(acfg["be_subdir"], "src", "main", "resources", "db")
        mig = af.run(["git", "diff", "origin/%s..HEAD" % release, "--", db_dir], cwd=work, check=False)
        old_image = compose_image(dcfg, dcfg["be_service"])
        set_compose_image(dcfg, dcfg["be_service"], image, logf)
        if changes is not None:
            changes.append({"part": "be", "service": dcfg["be_service"], "container": dcfg["be_container"],
                            "old_image": old_image, "new_image": image, "version": tag,
                            "migrations": bool(mig.strip()), "destructive": destructive_migrations(mig)})
        return tag
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", work], cwd=repo, check=False)


def _part_error(what, ex, logf=None):
    """Ghi rõ phần nào lỗi (FE / BE / rollout / repo tuỳ chỉnh) vào log + file log deploy → chuỗi để báo."""
    line = "%s lỗi: %s" % (what, (str(ex).splitlines() or [repr(ex)])[0][:300])
    log(line)
    kind = ("deploy_fe" if what.startswith("FE") else "deploy_be" if what.startswith("BE")
            else "rollout" if what.startswith("rollout") else "deploy_custom")
    qa_issues.record(kind, line, path=getattr(logf, "name", None), detail=str(ex)[-2000:])
    if logf:
        logf.write("\n### %s\n" % line)
        logf.flush()
    return line


QA_RUN_LOCK = os.path.join(envconf.autofix_root(), ".qa-run.lock")


def _flock_wait(fd, mode, minutes, waiting_msg):
    """flock có hạn chờ: True khi giữ được khoá, False khi quá `minutes` phút."""
    deadline, said = time.time() + minutes * 60, False
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            if not said:
                log(waiting_msg)
                said = True
            time.sleep(15)


def deploy_lock(dcfg):
    """Khoá ghi trên server: chờ mọi lượt QA (khoá đọc) xong. Trả fd (giữ tới khi QA của lượt này bắt đầu)."""
    fd = open(QA_RUN_LOCK, "a")
    minutes = float(dcfg.get("deploy_wait_qa_minutes") or 0)
    if not _flock_wait(fd, fcntl.LOCK_EX, minutes,
                       "đang có lượt QA trên server — chờ QA xong mới deploy (tối đa %g phút)" % minutes):
        msg = "chờ lượt QA đang chạy quá %g phút — vẫn deploy (lượt QA đó sẽ tự dừng vì server đổi)" % minutes
        log(msg)
        qa_issues.record("deploy_wait_qa_timeout", msg)
    return fd


def qa_lock(dcfg, fd=None):
    """Khoá đọc trong lúc QA: nhiều lượt QA chạy cùng lúc được, deploy phải đợi. fd của deploy_lock → hạ xuống khoá đọc."""
    fd = fd or open(QA_RUN_LOCK, "a")
    minutes = float(dcfg.get("qa_wait_deploy_minutes") or 0)
    if not _flock_wait(fd, fcntl.LOCK_SH, minutes,
                       "server đang được deploy — chờ deploy xong mới QA (tối đa %g phút)" % minutes):
        log("chờ deploy quá %g phút — vẫn QA (server đổi giữa chừng thì lượt QA tự dừng)" % minutes)
    return fd


def _http_status(url, user, password, timeout=15):
    req = urllib.request.Request(url, headers={"Authorization": "Basic " + base64.b64encode(
        ("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")})
    try:
        return urllib.request.urlopen(req, timeout=timeout).status
    except urllib.error.HTTPError as ex:
        return ex.code
    except OSError:
        return None  # mạng lỗi: không kết luận được tài khoản


def registry_preflight(dcfg):
    """Kiểm tra tài khoản registry trước khi build. Trả {"docker": lỗi | None, "api": lỗi | None}.
    docker: auth của `docker login <registry_host>` (~/.docker/config.json) — FE đẩy image, repo tuỳ chỉnh build-push.
    api: GIT2_USER / GIT2_PASSWORD trong registry_env_file — repo tuỳ chỉnh đọc tag qua Gitea API."""
    host = dcfg.get("registry_host")
    out = {"docker": None, "api": None}
    if not host:
        return out
    try:
        with open(os.path.expanduser("~/.docker/config.json"), encoding="utf-8") as f:
            auth = ((json.load(f).get("auths") or {}).get(host) or {}).get("auth")
    except (OSError, ValueError):
        auth = None
    if auth:  # dùng credsStore / chưa login thì không kiểm tra được ở đây (để lệnh build tự báo)
        user, _, password = base64.b64decode(auth).decode("utf-8", "replace").partition(":")
        if _http_status("https://%s/v2/" % host, user, password) == 401:
            out["docker"] = ("tài khoản docker login của %s (%s) bị từ chối — mật khẩu đã đổi? Chạy: docker login %s -u %s"
                             % (host, user, host, user))
    env_file = os.path.expanduser(dcfg.get("registry_env_file") or "")
    if env_file and os.path.exists(env_file):
        vals = {}
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*(?:export\s+)?(GIT2_USER|GIT2_PASSWORD)\s*=\s*(.*?)\s*$", line)
                if m:
                    vals[m.group(1)] = m.group(2).strip("'\"")
        if vals.get("GIT2_USER") and vals.get("GIT2_PASSWORD") and \
                _http_status("https://%s/api/v1/user" % host, vals["GIT2_USER"], vals["GIT2_PASSWORD"]) == 401:
            out["api"] = ("GIT2_USER / GIT2_PASSWORD trong %s (%s) bị %s từ chối — mật khẩu đã đổi? Sửa file đó"
                          % (dcfg.get("registry_env_file"), vals["GIT2_USER"], host))
    return out


def deploy_parts(acfg, dcfg, root, logf, commits, drift=None, bdrift=None):
    """
    Build + đưa lên server từng phần, phần này lỗi không chặn phần kia: FE (commit mới → deploy_fe; FE lệch → recover_fe),
    BE (deploy_be), rồi rollout các image đã build xong (BE build lỗi vẫn rollout FE đã docker load), rồi repo tuỳ chỉnh.
    → (parts đã chạy trên server, fe_version đã rollout hoặc None, errors ["FE build/deploy lỗi: …", "BE build lỗi: …"]).
    """
    parts, errors, changes, built, fe_version = [], [], [], {}, None
    skip_custom = None
    if commits.get("FE") or drift or any(commits.get(r["label"]) for r in acfg.get("custom_deploy") or []):
        pre = registry_preflight(dcfg)
        if pre["docker"] and (commits.get("FE") or drift):
            errors.append("FE chưa build: " + pre["docker"])
            qa_issues.record("registry_auth", pre["docker"], cause="registry_auth", path=logf.name)
            commits, drift = dict(commits, FE=[]), None
        skip_custom = pre["docker"] or pre["api"]
    if commits.get("FE") or drift:
        try:
            if commits.get("FE"):
                v = deploy_fe(acfg, dcfg, root, logf, changes)
            else:
                v = recover_fe(acfg, dcfg, root, logf, drift, changes)
            built["fe"] = "FE %s" % v
        except Exception as ex:  # noqa: BLE001 — FE lỗi vẫn deploy BE
            errors.append(_part_error("FE build/deploy" if commits.get("FE") else "FE deploy lại (%s)" % drift["latest"],
                                      ex, logf))
    if commits.get("BE"):
        try:
            built["be"] = "BE %s:%s" % (dcfg["be_image"], deploy_be(acfg, dcfg, root, logf, changes))
        except Exception as ex:  # noqa: BLE001 — BE lỗi vẫn rollout FE đã build + docker load
            errors.append(_part_error("BE build/deploy", ex, logf))
    elif bdrift:
        try:  # image đã build + docker load ở lượt trước, chỉ rollout lại
            old_image = compose_image(dcfg, dcfg["be_service"])
            set_compose_image(dcfg, dcfg["be_service"], bdrift["image"], logf)
            changes.append({"part": "be", "service": dcfg["be_service"], "container": dcfg["be_container"],
                            "old_image": old_image, "new_image": bdrift["image"], "version": bdrift["version"],
                            "migrations": bdrift["migrations"], "destructive": bdrift["destructive"]})
            built["be"] = "BE %s (rollout lại)" % bdrift["image"]
        except Exception as ex:  # noqa: BLE001
            errors.append(_part_error("BE rollout lại (%s)" % bdrift["image"], ex, logf))
    if changes:
        names = "+".join(ch["part"].upper() for ch in changes)
        try:
            rollout(dcfg, changes, logf)
            parts += [built[ch["part"]] for ch in changes if ch["part"] in built]
            fe_version = next((ch["version"] for ch in changes if ch["part"] == "fe"), None)
            if errors:
                log("đã rollout %s dù phần khác lỗi" % ", ".join(parts))
        except Exception as ex:  # noqa: BLE001
            errors.append(_part_error("rollout %s" % names, ex, logf))
    for r in acfg.get("custom_deploy") or []:
        if commits.get(r["label"]) and skip_custom:
            errors.append("%s chưa build: %s" % (r["label"], skip_custom))
            qa_issues.record("registry_auth", skip_custom, cause="registry_auth", path=logf.name)
            continue
        if commits.get(r["label"]):
            try:
                parts.append("%s %s" % (r["label"], deploy_custom(acfg, dcfg, r, root, logf)))
            except Exception as ex:  # noqa: BLE001
                errors.append(_part_error(r["label"], ex, logf))
    return parts, fe_version, errors


def _deploy_error_msg(errors, parts, logf):
    msg = "deploy lỗi: %s (log %s)" % (" | ".join(errors), logf.name)
    return msg + (" — vẫn đã deploy %s" % ", ".join(parts) if parts else "")


def _compose_state(**kw):
    try:
        with open(COMPOSE_STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.update(kw, updated_at=datetime.now().isoformat(timespec="seconds"))
    tmp = COMPOSE_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, COMPOSE_STATE)


def remote_stream(dcfg, command, logf=None, timeout=1800):
    """Như remote() nhưng đọc output từng dòng và ghi ngay vào COMPOSE_LIVE (dashboard đọc trực tiếp).
    Mã != 0 → RuntimeError kèm đuôi output (giống sh()); quá timeout → kill + TimeoutExpired."""
    env = dict(os.environ, SSHPASS=dcfg["password"])
    cmd = ["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=20",
           "%s@%s" % (dcfg["user"], dcfg["host"]), command]
    return _stream(cmd, command, env, logf, timeout)


def _stream(cmd, label, env=None, logf=None, timeout=1800):
    started = time.time()
    out = []
    with open(COMPOSE_LIVE, "a", encoding="utf-8") as live:
        live.write("\n===== %s  $ %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), label))
        live.flush()
        _compose_state(running=True, command=label)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                                env=env, stdin=subprocess.DEVNULL, bufsize=1, start_new_session=True)

        def kill():  # cả nhóm tiến trình (sshpass → ssh), không thì ssh con vẫn giữ pipe và vòng đọc không dừng
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        timer = threading.Timer(timeout, kill)
        timer.start()
        try:
            for line in proc.stdout:
                out.append(line)
                live.write(line)
                live.flush()
            code = proc.wait()
        finally:
            timer.cancel()
        timed_out = time.time() - started >= timeout and code != 0
        live.write("===== %s  %s (%.0fs)\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                              "HẾT GIỜ" if timed_out else "mã thoát %s" % code, time.time() - started))
        live.flush()
    _compose_state(last_code=code)
    text = "".join(out)
    if logf:
        logf.write("\n$ %s\n%s" % (" ".join(cmd), text))
        logf.flush()
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, output=text)
    if code != 0:
        raise RuntimeError("%s → mã %s: %s" % (cmd[0], code, text.strip()[-400:]))
    return text


def compose_up(dcfg, logf=None):
    """docker compose up -d --force-recreate. Lỗi (thường là service healthcheck chưa kịp healthy lúc cả stack
    khởi động lại → compose bỏ ngang, các service phụ thuộc như nginx chưa start) thì chờ rồi chạy lại
    "docker compose up -d" (không recreate) để start nốt phần còn thiếu. Hết lượt vẫn lỗi → ném lỗi cuối."""
    with open(COMPOSE_LIVE, "w", encoding="utf-8") as live:
        live.write("# deploy %s@%s:%s — bắt đầu %s\n" % (dcfg["user"], dcfg["host"], dcfg["base"],
                                                       datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    _compose_state(running=True, started_at=datetime.now().isoformat(timespec="seconds"), last_code=None,
                   result=None, host=dcfg["host"])
    try:
        _compose_retry(dcfg, logf)
        result = "ok"
    except Exception:
        result = "error"
        raise
    finally:
        with open(COMPOSE_LIVE, "a", encoding="utf-8") as live:
            live.write("\n# kết thúc %s — %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                                  "THÀNH CÔNG" if result == "ok" else "LỖI"))
        _compose_state(running=False, result=result, finished_at=datetime.now().isoformat(timespec="seconds"))


def _compose_retry(dcfg, logf=None):
    try:
        remote_stream(dcfg, "cd %s && docker compose up -d --force-recreate" % dcfg["base"], logf)
        return
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        last = ex
    tries, wait = int(dcfg.get("compose_retry_tries", 3)), int(dcfg.get("compose_retry_wait_seconds", 45))
    for i in range(1, tries + 1):
        log("compose up lỗi (%s) → chờ %ds rồi chạy lại lần %d/%d"
            % (str(last).splitlines()[-1][:200], wait, i, tries))
        note = "\n# compose up lỗi → chờ %ds, chạy lại lần %d/%d\n" % (wait, i, tries)
        if logf:
            logf.write(note)
            logf.flush()
        with open(COMPOSE_LIVE, "a", encoding="utf-8") as live:
            live.write(note)
        time.sleep(wait)
        try:
            remote_stream(dcfg, "cd %s && docker compose up -d" % dcfg["base"], logf)
            log("compose up chạy lại lần %d thành công" % i)
            return
        except (RuntimeError, subprocess.TimeoutExpired) as ex:
            last = ex
    raise last


# ==== Rollout: đưa image mới vào chạy mà không dừng trang (blue-green qua container tạm) ===========================
# Luồng bluegreen cho một phần (FE hoặc BE), docker-compose.yml đã ghi image mới (deploy_fe / deploy_be):
#   0. preflight: nginx chạy, upstream <name> chỉ khai báo trong file riêng bg_*_upstream_file, container chính chạy
#      → không đạt thì dùng "service" (dừng ngắn) cho phần đó.
#   1. nginx trỏ chắc chắn về bản chính (dọn lần deploy dở trước), xoá <container>-next cũ nếu còn.
#   2. docker compose run -d --no-deps --name <container>-next <service>: cùng env_file / volume / mạng compose,
#      KHÔNG publish cổng host → không đụng bản đang chạy.
#   3. kiểm tra bản tạm qua mạng nội bộ (curl từ container nginx): FE trả index.html đúng version; BE
#      /actuator/health/container = 200 và /api/v1/ping < 500. BE: gắn alias mạng "soar" cho bản tạm (service nội bộ gọi
#      http://soar:8888) rồi kiểm tra lại.
#   4. ghi upstream → <container>-next, nginx -t, nginx -s reload (graceful); kiểm tra URL công khai.
#      Lỗi ở 2-4: nginx về bản chính, xoá bản tạm, trả image cũ vào docker-compose.yml → trang giữ bản cũ.
#   5. docker compose up -d --no-deps --force-recreate <service>: container chính (đúng tên, cổng host, nhãn compose)
#      chạy image mới; trong lúc này trang chạy trên bản tạm. Kiểm tra bản chính qua tên service compose.
#      Lỗi: GIỮ bản tạm phục vụ trang (đặt restart unless-stopped), báo lỗi để người xem.
#   6. upstream → tên service compose (chỉ container chính có alias này), reload, chờ drain, xoá bản tạm.

class RolloutError(RuntimeError):
    pass


def q(s):
    return shlex.quote(str(s))


def part_cfg(dcfg, ch):
    """Thông số bluegreen của một thay đổi {"part": "fe"|"be", "service", "container", ...}."""
    p = ch["part"]
    return {
        "upstream": dcfg["bg_%s_upstream" % p],
        "file": dcfg["bg_%s_upstream_file" % p],
        "port": int(dcfg["bg_%s_port" % p]),
        "next": ch["container"] + dcfg.get("bg_next_suffix", "-next"),
        # Host cho upstream của bản chính: tên service compose (alias chỉ container do compose up tạo có; container
        # tạm tạo bằng compose run không có) → khi bản tạm còn alias "soar" nginx vẫn chỉ trỏ đúng bản chính.
        "main_host": ch["service"],
    }


def upstream_conf(name, host, port, keepalive=64):
    return ("# Quản lý bởi op-watch deploy_qa.py (deploy bluegreen) — đừng sửa tay, deploy sẽ ghi đè.\n"
            "upstream %s {\n    server %s:%d;\n    keepalive %d;\n}\n" % (name, host, int(port), keepalive))


def nginx_reload_cmd(dcfg):
    n = q(dcfg["nginx_container"])
    return "docker exec %s nginx -t && docker exec %s nginx -s reload" % (n, n)


def cmd_write_upstream(dcfg, ch, host):
    """Ghi file upstream trỏ host, nginx -t rồi reload; nginx -t lỗi → trả file cũ (.prev) và thoát mã 1."""
    pc = part_cfg(dcfg, ch)
    f = q(pc["file"])
    return ("cd %s && printf '%%s' %s > %s.tmp && { [ ! -f %s ] || cp %s %s.prev; } && mv %s.tmp %s && "
            "{ %s || { echo 'nginx -t / reload lỗi → trả upstream cũ' >&2; [ ! -f %s.prev ] || mv %s.prev %s; "
            "%s; exit 1; }; }"
            % (dcfg["base"], q(upstream_conf(pc["upstream"], host, pc["port"])), f, f, f, f, f, f,
               nginx_reload_cmd(dcfg), f, f, f, nginx_reload_cmd(dcfg)))


def cmd_preflight(dcfg, ch):
    """In "PREFLIGHT:OK" hoặc "PREFLIGHT: <lý do>…" (chỉ đọc)."""
    pc = part_cfg(dcfg, ch)
    rx = q(r"^[[:space:]]*upstream[[:space:]]+%s[[:space:]]*\{" % pc["upstream"])
    f, n, c = q(pc["file"]), q(dcfg["nginx_container"]), q(ch["container"])
    confdir = q(os.path.dirname(pc["file"]) or ".")
    return ("cd %s || { echo 'PREFLIGHT: không vào được thư mục compose'; exit 0; }; r=''; "
            "[ \"$(docker inspect -f '{{.State.Running}}{{.State.Restarting}}' %s 2>/dev/null)\" = truefalse ] "
            "|| r=\"$r nginx-%s-không-chạy-hoặc-đang-restart\"; "
            "[ -f %s ] || r=\"$r thiếu-file-%s\"; "
            "k=$(grep -lE %s %s/*.conf 2>/dev/null | wc -l); "
            "{ [ \"$k\" = 1 ] && grep -qE %s %s; } || r=\"$r upstream-%s-khai-báo-ở-$k-file-.conf(cần-đúng-1:-%s)\"; "
            "[ \"$(docker inspect -f '{{.State.Running}}' %s 2>/dev/null)\" = true ] || r=\"$r container-%s-không-chạy\"; "
            "echo \"PREFLIGHT:${r:-OK}\""
            % (dcfg["base"], n, dcfg["nginx_container"], f, pc["file"], rx, confdir, rx, f, pc["upstream"],
               pc["file"], c, ch["container"]))


def cmd_ensure_stack(dcfg, rounds=18):
    """Trước rollout: BE đã thoát → docker start; nginx không chạy / đang restart (vd. sau khi server khởi động lại,
    BE không tự lên → nginx "host not found in upstream") → compose up -d --no-recreate (chỉ dựng container đang
    dừng / thiếu, KHÔNG tạo lại container đang chạy bằng image mới trong compose) rồi chờ nginx ổn định
    (chạy, không restart, RestartCount đứng yên 10s). In "STACK:OK…" hoặc "STACK: <lý do>"."""
    n, b = q(dcfg["nginx_container"]), q(dcfg["be_container"])
    return ("cd %s || { echo 'STACK: không vào được thư mục compose'; exit 0; }; fx=''; "
            "case \"$(docker inspect -f '{{.State.Status}}' %s 2>/dev/null)\" in exited|dead|created) "
            "docker start %s >/dev/null 2>&1 && fx=\"$fx docker-start-%s\";; esac; "
            "up() { [ \"$(docker inspect -f '{{.State.Running}}{{.State.Restarting}}' %s 2>/dev/null)\" = truefalse ]; }; "
            "stable() { up || { sleep 10; return 1; }; c=$(docker inspect -f '{{.RestartCount}}' %s); sleep 10; "
            "up && [ \"$(docker inspect -f '{{.RestartCount}}' %s)\" = \"$c\" ]; }; "
            "if ! stable; then docker logs --tail 5 %s 2>&1 | sed 's/^/nginx: /'; "
            "docker compose up -d --no-recreate >/dev/null 2>&1 && fx=\"$fx compose-up-no-recreate\"; i=0; "
            "until stable; do i=$((i+1)); [ $i -ge %d ] && { docker logs --tail 5 %s 2>&1 | sed 's/^/nginx: /'; "
            "echo \"STACK: nginx-%s-vẫn-không-ổn-định${fx:+ (đã thử:$fx)}\"; exit 0; }; done; fi; "
            "echo \"STACK:OK${fx:+ (đã sửa:$fx)}\""
            % (dcfg["base"], b, b, dcfg["be_container"], n, n, n, n, int(rounds), n, dcfg["nginx_container"]))


def parse_stack(out):
    """→ (ok, chi tiết)."""
    m = re.search(r"STACK:(.*)", out or "")
    if not m:
        return False, "không đọc được kết quả kiểm tra stack"
    why = m.group(1).strip()
    return why.startswith("OK"), why


def parse_preflight(out):
    """→ (ok, lý do)."""
    m = re.search(r"PREFLIGHT:(.*)", out or "")
    if not m:
        return False, "không đọc được kết quả preflight"
    why = m.group(1).strip()
    return why == "OK", why


def cmd_next_start(dcfg, ch):
    pc = part_cfg(dcfg, ch)
    return ("cd %s && docker rm -f %s >/dev/null 2>&1; docker compose run -d --no-deps --name %s %s"
            % (dcfg["base"], q(pc["next"]), q(pc["next"]), q(ch["service"])))


def cmd_next_net(dcfg, ch, aliases, only_if_service_alias=False):
    """Nối lại bản tạm vào mạng compose với đúng các alias cho trước (docker tự thêm tên container).
    - BE: aliases=[be_container] ("soar") để service nội bộ gọi http://soar:8888 vẫn có bản trả lời trong lúc
      container chính tạo lại. Chạy SAU khi bản tạm đã kiểm tra sống và TRƯỚC khi nginx trỏ sang (nối lại đổi IP).
    - only_if_service_alias: chỉ làm khi bản tạm lỡ có alias = tên service compose (alias dành riêng cho bản chính,
      upstream "bản chính" dùng tên này)."""
    pc = part_cfg(dcfg, ch)
    nx = q(pc["next"])
    cond = ""
    if only_if_service_alias:
        cond = ("docker inspect -f '{{range .NetworkSettings.Networks}}{{.Aliases}} {{end}}' %s | grep -qw %s || "
                "{ echo 'bản tạm không có alias %s'; exit 0; }; " % (nx, q(ch["service"]), ch["service"]))
    return ("set -e; %sNETS=$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' %s); "
            "set -- $NETS; docker network disconnect \"$1\" %s; docker network connect %s\"$1\" %s; "
            "echo \"%s nối lại mạng $1, alias: %s\""
            % (cond, nx, nx, "".join("--alias %s " % q(a) for a in aliases), nx, pc["next"],
               ",".join(aliases) or "(chỉ tên container)"))


def cmd_probe(dcfg, ch, host, container):
    """Một lần kiểm tra (chỉ đọc): in "PROBE state=<trạng thái container> ok=<0|1> detail=<…>"."""
    pc = part_cfg(dcfg, ch)
    n = q(dcfg["nginx_container"])
    base = "http://%s:%d" % (host, pc["port"])
    head = "st=$(docker inspect -f '{{.State.Status}}' %s 2>/dev/null) || st=missing; st=${st:-missing}; " % q(container)
    if ch["part"] == "fe":
        return (head + "body=$(docker exec %s curl -s --max-time 10 %s 2>/dev/null); "
                "case \"$body\" in *%s*) ok=1;; *) ok=0;; esac; "
                "echo \"PROBE state=$st ok=$ok detail=index.html-${#body}-byte\""
                % (n, q(base + "/"), q('content="%s"' % ch["version"])))
    return (head + "h=$(docker exec %s curl -s -o /dev/null -w '%%{http_code}' --max-time 10 %s 2>/dev/null); "
            "p=$(docker exec %s curl -s -o /dev/null -w '%%{http_code}' --max-time 10 %s 2>/dev/null); "
            "ok=0; [ \"$h\" = 200 ] && [ \"${p:-000}\" -ge 200 ] 2>/dev/null && [ \"$p\" -lt 500 ] && ok=1; "
            "echo \"PROBE state=$st ok=$ok detail=health-$h-ping-$p\""
            % (n, q(base + dcfg.get("bg_be_health_path", "/actuator/health/container")), n, q(base + "/api/v1/ping")))


def parse_probe(out):
    """→ (trạng thái container, ok, chi tiết)."""
    m = re.search(r"PROBE state=(\S*) ok=(\d) detail=(\S*)", out or "")
    if not m:
        return "unknown", False, (out or "").strip()[-120:]
    return m.group(1), m.group(2) == "1", m.group(3)


def cmd_recreate_main(dcfg, ch):
    return "cd %s && docker compose up -d --no-deps --force-recreate %s" % (dcfg["base"], q(ch["service"]))


def cmd_service_up(dcfg, services):
    """Strategy service: chỉ tạo lại các service đổi image, rồi reload nginx (nginx phân giải tên container lúc
    nạp cấu hình → container mới đổi IP mà không reload thì 502). nginx không chạy → start riêng nó (--no-deps)."""
    n = q(dcfg["nginx_container"])
    return ("cd %s && docker compose up -d --no-deps --force-recreate %s && "
            "if [ \"$(docker inspect -f '{{.State.Running}}' %s 2>/dev/null)\" = true ]; then %s; "
            "else docker compose up -d --no-deps %s; fi"
            % (dcfg["base"], " ".join(q(s) for s in services), n, nginx_reload_cmd(dcfg), q(dcfg["nginx_service"])))


DESTRUCTIVE_RX = re.compile(
    r"<\s*(dropColumn|dropTable|renameColumn|renameTable|dropView|modifyDataType|addNotNullConstraint|"
    r"dropNotNullConstraint|dropForeignKeyConstraint|dropUniqueConstraint|dropPrimaryKey|dropSequence|mergeColumns)\b"
    r"|\b(DROP\s+(TABLE|COLUMN|VIEW|CONSTRAINT|INDEX)|RENAME\s+(TO|COLUMN)|ALTER\s+COLUMN\s+\S+\s+(TYPE|SET\s+NOT\s+NULL)"
    r"|TRUNCATE\b)", re.I)


def destructive_migrations(diff_text):
    """Dòng thêm mới (+) trong diff thư mục db/ có thay đổi schema không tương thích ngược → danh sách (tối đa 10)."""
    out = []
    for line in (diff_text or "").splitlines():
        if line.startswith("+") and not line.startswith("+++") and DESTRUCTIVE_RX.search(line):
            out.append(line[1:].strip()[:160])
            if len(out) >= 10:
                break
    return out


def _live_note(text, logf=None):
    with open(COMPOSE_LIVE, "a", encoding="utf-8") as live:
        live.write("# %s %s\n" % (datetime.now().strftime("%H:%M:%S"), text))
    if logf:
        logf.write("\n# %s\n" % text)
        logf.flush()
    log(text)


class Runner:
    """Chạy lệnh trên server (ghi compose-live cho dashboard) hoặc, khi dry=True, chỉ in lệnh sẽ chạy."""

    def __init__(self, dcfg, logf=None, dry=False):
        self.dcfg, self.logf, self.dry, self.plan = dcfg, logf, dry, []

    def run(self, command, timeout=1800, quiet=False, fake=""):
        """quiet: lệnh đọc / kiểm tra lặp lại — không stream vào compose-live (tránh làm rối log)."""
        if self.dry:
            self.plan.append(command)
            print("$ " + command)
            return fake
        if quiet:
            return remote(self.dcfg, command, self.logf, timeout=timeout)
        return remote_stream(self.dcfg, command, self.logf, timeout=timeout)

    def note(self, text):
        if self.dry:
            print("# " + text)
        else:
            _live_note(text, self.logf)

    def sleep(self, seconds):
        if not self.dry:
            time.sleep(seconds)


def wait_healthy(rn, ch, host, container, minutes):
    """Kiểm tra lặp tới khi ok / hết giờ / container đã thoát. → (ok, chi tiết lần cuối)."""
    deadline, started, last, n = time.time() + minutes * 60, time.time(), "", 0
    while True:
        try:
            out = rn.run(cmd_probe(rn.dcfg, ch, host, container), timeout=90, quiet=True,
                         fake="PROBE state=running ok=1 detail=dry-run")
        except (RuntimeError, subprocess.TimeoutExpired) as ex:
            out = str(ex)
        st, ok, detail = parse_probe(out)
        last = "%s state=%s %s" % (host, st, detail)
        n += 1
        if ok:
            rn.note("%s sống sau %.0fs (%s)" % (host, time.time() - started, detail))
            return True, last
        if st in ("exited", "dead", "missing"):
            return False, last
        if n == 1 or n % 6 == 0:
            rn.note("chờ %s sống… %s (%.0fs)" % (host, last, time.time() - started))
        if time.time() >= deadline:
            return False, last
        rn.sleep(10)


def public_ok(dcfg, ch, minutes=2):
    """Sau khi nginx trỏ sang bản tạm: URL công khai trả đúng (FE version / API < 500)."""
    deadline = time.time() + minutes * 60
    while True:
        try:
            if ch["part"] == "fe":
                html = urllib.request.urlopen(dcfg["fe_url"] + "/", timeout=15).read().decode("utf-8", "replace")
                if ('content="%s"' % ch["version"]) in html:
                    return True
            else:
                try:
                    urllib.request.urlopen(dcfg["api_url"] + "/api/v1/ping", timeout=15)
                    return True
                except urllib.error.HTTPError as ex:
                    if ex.code < 500:
                        return True
        except OSError:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(10)


def _restore_image(rn, ch):
    """Trả image cũ vào docker-compose.yml (bản mới không lên — compose up sau này không kéo nhầm bản lỗi)."""
    if not ch.get("old_image"):
        rn.note("không biết image cũ của %s — docker-compose.yml vẫn ghi %s, cần sửa tay" % (ch["service"],
                                                                                         ch["new_image"]))
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    try:
        rn.run("cd %s && cp docker-compose.yml docker-compose.yml.bak-%s-rollback-%s && "
               "sed -i '/^  %s:/,/^  [a-z]/ s|^\\(\\s*image:\\s*\\).*|\\1%s|' docker-compose.yml"
               % (rn.dcfg["base"], stamp, ch["service"], ch["service"], ch["old_image"]), timeout=60)
        rn.note("docker-compose.yml: %s trả lại image cũ %s" % (ch["service"], ch["old_image"]))
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        rn.note("trả image cũ lỗi: %s" % str(ex)[:200])


def _abort_next(rn, ch, pc, point_main):
    """Bản mới không đạt: (nếu đã chuyển) nginx về bản chính, xoá bản tạm, trả image cũ."""
    if point_main:
        try:
            rn.run(cmd_write_upstream(rn.dcfg, ch, pc["main_host"]), timeout=120)
        except (RuntimeError, subprocess.TimeoutExpired) as ex:
            rn.note("CẢNH BÁO: trỏ nginx về bản chính lỗi: %s" % str(ex)[:200])
    try:
        rn.run("docker logs --tail 60 %s 2>&1; docker rm -f %s" % (q(pc["next"]), q(pc["next"])), timeout=120)
    except (RuntimeError, subprocess.TimeoutExpired):
        pass
    _restore_image(rn, ch)


def bluegreen_part(rn, ch):
    """Rollout bluegreen một phần. → "ok" | "fallback" (server chưa sẵn sàng, chưa đụng gì). Lỗi → RolloutError."""
    dcfg = rn.dcfg
    pc = part_cfg(dcfg, ch)
    minutes = float(dcfg.get("bg_health_minutes", 10))
    ok, why = parse_preflight(rn.run(cmd_preflight(dcfg, ch), timeout=60, quiet=True, fake="PREFLIGHT:OK"))
    if not ok:
        rn.note("bluegreen %s: server chưa sẵn sàng (%s) → dùng cách 'service'" % (ch["part"].upper(), why))
        return "fallback"
    rn.note("bluegreen %s: %s → %s qua container tạm %s" % (ch["part"].upper(), ch.get("old_image"),
                                                              ch["new_image"], pc["next"]))
    # 1. trạng thái sạch: trang chính trỏ bản chính, không còn bản tạm của lần trước
    rn.run(cmd_write_upstream(dcfg, ch, pc["main_host"]), timeout=120)
    # 2-3. dựng + kiểm tra bản tạm
    try:
        rn.run(cmd_next_start(dcfg, ch), timeout=600)
        good, last = wait_healthy(rn, ch, pc["next"], pc["next"], minutes)
        if good:
            if ch["part"] == "be" and dcfg.get("bg_be_aliases", True):
                rn.run(cmd_next_net(dcfg, ch, [ch["container"]]), timeout=120)
            else:
                rn.run(cmd_next_net(dcfg, ch, [], only_if_service_alias=True), timeout=120)
            good, last = wait_healthy(rn, ch, pc["next"], pc["next"], 2)
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        good, last = False, str(ex).splitlines()[-1][:200] if str(ex) else repr(ex)
    if not good:
        _abort_next(rn, ch, pc, point_main=False)
        raise RolloutError("%s bản mới %s không lên (%s) — đã xoá container tạm, trang GIỮ bản cũ %s"
                           % (ch["part"].upper(), ch["new_image"], last, ch.get("old_image")))
    # 4. chuyển trang chính sang bản tạm
    try:
        rn.run(cmd_write_upstream(dcfg, ch, pc["next"]), timeout=120)
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        _abort_next(rn, ch, pc, point_main=True)
        raise RolloutError("%s: nginx không chuyển được sang bản tạm (%s) — trang GIỮ bản cũ"
                           % (ch["part"].upper(), str(ex).splitlines()[-1][:200]))
    if not rn.dry and not public_ok(dcfg, ch):
        _abort_next(rn, ch, pc, point_main=True)
        raise RolloutError("%s: sau khi chuyển nginx, URL công khai không trả đúng bản mới — đã trỏ lại bản cũ"
                           % ch["part"].upper())
    rn.note("%s: trang chính đang chạy bản tạm %s (%s)" % (ch["part"].upper(), pc["next"], ch["new_image"]))
    # 5. tạo lại container chính bằng image mới (trang vẫn phục vụ từ bản tạm)
    try:
        rn.run(cmd_recreate_main(dcfg, ch), timeout=900)
        good, last = wait_healthy(rn, ch, pc["main_host"], ch["container"], minutes)
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        good, last = False, str(ex).splitlines()[-1][:200] if str(ex) else repr(ex)
    if not good:
        try:
            rn.run("docker update --restart unless-stopped %s" % q(pc["next"]), timeout=60)
        except (RuntimeError, subprocess.TimeoutExpired):
            pass
        raise RolloutError("%s: container chính %s chưa lên với image mới (%s) — trang VẪN CHẠY bằng container tạm "
                           "%s (bản mới). Cần xem tay: sửa %s rồi trỏ %s về %s:%d, nginx -s reload, docker rm -f %s"
                           % (ch["part"].upper(), ch["container"], last, pc["next"], ch["container"], pc["file"],
                              pc["main_host"], pc["port"], pc["next"]))
    # 6. trỏ về bản chính, drain, xoá bản tạm
    rn.run(cmd_write_upstream(dcfg, ch, pc["main_host"]), timeout=120)
    rn.sleep(int(dcfg.get("bg_drain_seconds", 15)))
    try:
        # reload lần nữa sau khi xoá: nginx phân giải tên lúc nạp cấu hình, không giữ IP của bản tạm đã xoá
        rn.run("docker rm -f %s && %s" % (q(pc["next"]), nginx_reload_cmd(dcfg)), timeout=120)
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        rn.note("xoá %s / reload nginx lỗi (%s) — xem tay" % (pc["next"], str(ex)[:120]))
    rn.note("%s: xong, trang chính chạy %s trên %s" % (ch["part"].upper(), ch["new_image"], ch["container"]))
    return "ok"


def plan_parts(dcfg, changes, strategy=None):
    """→ [(change, cách)] với cách ∈ bluegreen | service; strategy recreate → [] (rollout chạy compose cũ)."""
    strategy = strategy or dcfg.get("deploy_strategy") or "bluegreen"
    if strategy not in STRATEGIES:
        raise RolloutError("DEPLOY_STRATEGY=%s không hợp lệ (%s)" % (strategy, "|".join(STRATEGIES)))
    if strategy == "recreate":
        return []
    parts = [p.lower() for p in (dcfg.get("bg_parts") or [])]
    out = []
    for ch in changes:
        how = "bluegreen" if strategy == "bluegreen" and ch["part"] in parts else "service"
        if how == "bluegreen" and ch["part"] == "be" and ch.get("destructive") \
                and dcfg.get("bg_be_destructive", "fallback") != "ignore":
            how = "service"
        out.append((ch, how))
    return out


def rollout(dcfg, changes, logf=None, dry=False, strategy=None):
    """Đưa các image mới (changes từ deploy_fe / deploy_be) vào chạy theo DEPLOY_STRATEGY. Ghi compose-live như
    compose_up để dashboard theo dõi. Lỗi → ném lỗi (run_all báo DEPLOY 86 LỖI, không QA)."""
    strategy = strategy or dcfg.get("deploy_strategy") or "bluegreen"
    if strategy == "recreate":
        if dry:
            print("$ cd %s && docker compose up -d --force-recreate   # strategy recreate (cách cũ)" % dcfg["base"])
            return
        compose_up(dcfg, logf)
        return
    plan = plan_parts(dcfg, changes, strategy)
    rn = Runner(dcfg, logf, dry)
    if not dry:
        with open(COMPOSE_LIVE, "w", encoding="utf-8") as live:
            live.write("# deploy %s@%s:%s — %s — bắt đầu %s\n" % (
                dcfg["user"], dcfg["host"], dcfg["base"], strategy, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        _compose_state(running=True, started_at=datetime.now().isoformat(timespec="seconds"), last_code=None,
                       result=None, host=dcfg["host"])
    result, errors = "error", []
    try:
        ok, why = parse_stack(rn.run(cmd_ensure_stack(dcfg), timeout=600, quiet=True, fake="STACK:OK"))
        if not ok:
            raise RolloutError("server chưa sẵn sàng trước rollout: %s" % why)
        if why != "OK":
            rn.note("server: %s" % why)
        service_list = []
        for ch, how in plan:
            if how == "service" and ch["part"] == "be" and ch.get("destructive") and strategy == "bluegreen":
                rn.note("BE có migration phá cấu trúc → không chạy song song bản cũ / mới, dùng 'service': %s"
                        % "; ".join(ch["destructive"][:3]))
            if how == "bluegreen":
                try:
                    if bluegreen_part(rn, ch) == "ok":
                        continue
                except RolloutError as ex:  # phần này giữ bản cũ / bản tạm; vẫn làm tiếp phần còn lại
                    rn.note("LỖI: %s" % ex)
                    errors.append(str(ex))
                    continue
            service_list.append(ch["service"])
        if service_list:
            rn.note("tạo lại (dừng ngắn): %s" % ", ".join(service_list))
            rn.run(cmd_service_up(dcfg, service_list), timeout=1800)
        if errors:
            raise RolloutError(" | ".join(errors))
        result = "ok"
    finally:
        if not dry:
            with open(COMPOSE_LIVE, "a", encoding="utf-8") as live:
                live.write("\n# kết thúc %s — %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                                      "THÀNH CÔNG" if result == "ok" else "LỖI"))
            _compose_state(running=False, result=result, finished_at=datetime.now().isoformat(timespec="seconds"))


def revive_be(dcfg, logf=None):
    """BE thoát (vd. lúc compose up Postgres chưa nhận kết nối → Liquibase lỗi, exit 1) thì start lại.
    Trả về True nếu đã start lại."""
    try:
        st = remote(dcfg, "docker inspect -f '{{.State.Status}}' %s" % dcfg["be_container"], timeout=60).strip()
    except (RuntimeError, subprocess.TimeoutExpired):
        return False
    if st not in ("exited", "dead", "created"):
        return False
    log("BE container %s đang %s → docker start lại" % (dcfg["be_container"], st))
    try:
        remote(dcfg, "docker start %s" % dcfg["be_container"], logf, timeout=120)
        return True
    except (RuntimeError, subprocess.TimeoutExpired) as ex:
        log("docker start %s lỗi: %s" % (dcfg["be_container"], ex))
        return False


def soar_server(dcfg):
    """Server kiểu SOAR (deploy.json: ping /api/v1/ping, version FE trong meta, container BE qua ssh)?"""
    return dcfg.get("_inherit", True)


def ping_url(dcfg):
    """URL kiểm tra API sống: ping_path của dự án, kiểu SOAR /api/v1/ping, còn lại gốc API (trả < 500 là sống)."""
    path = dcfg.get("ping_path") or ("/api/v1/ping" if soar_server(dcfg) else "/")
    return dcfg["api_url"].rstrip("/") + "/" + path.lstrip("/")


def wait_up(dcfg, fe_version, minutes=None, revive=True):
    """Chờ FE trả đúng version (nếu deploy FE) và API trả lời (401 khi chưa đăng nhập = đã sống).
    BE thoát giữa chừng thì start lại (tối đa be_restart_tries lần)."""
    deadline = time.time() + (dcfg["wait_minutes"] if minutes is None else minutes) * 60
    tries, last_check = int(dcfg.get("be_restart_tries", 3)), 0
    while time.time() < deadline:
        if revive and soar_server(dcfg) and tries > 0 and time.time() - last_check >= 30:
            last_check = time.time()
            if revive_be(dcfg):
                tries -= 1
        ok_fe = ok_api = False
        try:
            html = urllib.request.urlopen(dcfg["fe_url"] + "/", timeout=15).read().decode("utf-8", "replace")
            ok_fe = not fe_version or ('content="%s"' % fe_version) in html
        except OSError:
            pass
        ok_api = api_alive(dcfg)
        if ok_fe and ok_api:
            return True
        time.sleep(15)
    return False


def fingerprint(dcfg):
    """Dấu bản đang chạy: version FE (meta index.html) + image và thời điểm khởi động container BE."""
    fp = {"fe": None, "be": None, "be_started": None}
    try:
        html = urllib.request.urlopen(dcfg["fe_url"] + "/", timeout=20).read().decode("utf-8", "replace")
        m = re.search(r'<meta name="version" content="([^"]*)"', html)
        # không có meta version (app khác SOAR): dấu = băm nội dung trang (đổi khi deploy bản build mới)
        fp["fe"] = m.group(1) if m else (None if soar_server(dcfg) else "html-" + hashlib.sha1(html.encode()).hexdigest()[:10])
    except OSError:
        pass
    if not soar_server(dcfg) or not dcfg.get("host"):
        return fp
    try:
        out = remote(dcfg, "docker inspect -f '{{.Config.Image}}|{{.State.StartedAt}}' %s" % dcfg["be_container"],
                     timeout=60).strip()
        fp["be"], _, fp["be_started"] = out.partition("|")
    except (RuntimeError, subprocess.TimeoutExpired):
        pass
    return fp


def describe_change(old, new):
    parts = []
    if old.get("fe") != new.get("fe"):
        parts.append("FE %s → %s" % (old.get("fe"), new.get("fe")))
    if old.get("be") != new.get("be"):
        parts.append("BE %s → %s" % (old.get("be"), new.get("be")))
    elif old.get("be_started") != new.get("be_started"):
        parts.append("BE khởi động lại")
    return ", ".join(parts)


def api_alive(dcfg):
    try:
        urllib.request.urlopen(ping_url(dcfg), timeout=15)
        return True
    except urllib.error.HTTPError as ex:
        return ex.code < 500
    except OSError:
        return False


def _pending_read():
    try:
        with open(PENDING, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return [], {}
    return list(data.get("tickets") or []), dict(data.get("added") or {})


def load_pending():
    return _pending_read()[0]


class _PendingLock:
    """Khoá đọc-sửa-ghi qa-pending.json: lượt QA (nhiều luồng) và autofix (QA SAI → thêm lại) cùng ghi."""
    def __enter__(self):
        os.makedirs(os.path.dirname(PENDING), exist_ok=True)
        self.fd = open(PENDING + ".lock", "a")
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.fd.close()


def _now_us():
    return datetime.now().isoformat(timespec="microseconds")


def _pending_write(tickets, reason, added):
    """added: {ticket: mốc thêm}. Chỉ add_pending (thêm lại từ bên ngoài, vd autofix QA SAI) ghi mốc thật; ticket do
    chính lượt QA ghi vào (còn lại / hàng chờ lúc bắt đầu) để mốc rỗng — nếu ghi "bây giờ" thì mốc đó muộn hơn lúc
    ticket bắt đầu QA và ticket không bao giờ bị bỏ khỏi hàng chờ dù đã QA xong (19/11 12:00: 6 ticket đã chuyển tester
    vẫn hiện "Chờ QA trên server")."""
    tickets = sorted(set(tickets))
    added = {t: added.get(t) or "" for t in tickets}
    with open(PENDING + ".tmp", "w", encoding="utf-8") as f:
        json.dump({"tickets": tickets, "reason": reason, "updated": datetime.now().isoformat(timespec="seconds"),
                   "added": added}, f, ensure_ascii=False, indent=1)
    os.replace(PENDING + ".tmp", PENDING)


def add_pending(ids, reason=""):
    """Thêm (hoặc thêm lại) ticket vào hàng chờ, ghi mốc thêm = bây giờ: lượt QA đang chạy không xoá mất nó."""
    with _PendingLock():
        tickets, added = _pending_read()
        for t in ids:
            added[t] = _now_us()
        _pending_write(set(tickets) | set(ids), reason, added)


QA_TOOL_RETRY_MAX = 3  # lỗi công cụ QA (Gemini treo / không trả kết quả) trên cùng một bản build: thử lại tối đa


def acquire_qa_account(dcfg, wait_s=1800):
    """Giữ riêng một tài khoản trong qa_account_pool cho lượt QA (khoá file, không chặn lượt khác).
    → (tên tài khoản hoặc "" khi không cấu hình nhóm, file khoá cần đóng hoặc None). Hết chỗ thì chờ."""
    accounts = (dcfg.get("accounts") or {})
    pool = [a for a in (dcfg.get("qa_account_pool") or []) if a in accounts]
    if not pool:
        return "", None
    os.makedirs(envconf.CACHE_DIR, mode=0o700, exist_ok=True)
    deadline = time.time() + wait_s
    while True:
        for name in pool:
            lk = open(os.path.join(envconf.CACHE_DIR, "qa-account-%s.lock" % name), "w")
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return name, lk
            except OSError:
                lk.close()
        if time.time() > deadline:  # cả nhóm bận quá lâu: dùng chung tài khoản đầu (như trước khi có nhóm)
            return pool[0], None
        time.sleep(5)


def tool_errors(display_id, build, add=False):
    """Số lần QA lỗi công cụ của ticket trên bản build (add=True: cộng thêm 1). Bản build khác thì đếm lại từ 0."""
    path = os.path.join(envconf.autofix_root(), "qa-tool-errors.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    cur = data.get(display_id) or {}
    n = cur.get("n", 0) if cur.get("build") == build else 0
    if add:
        n += 1
        data[display_id] = {"build": build, "n": n, "at": datetime.now().isoformat(timespec="seconds")}
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(path + ".tmp", path)
    return n


def _merged_pending(waiting, done, remaining, retry, current=None):
    """Hàng chờ mới = (file hiện tại ∪ hàng chờ lúc bắt đầu) − đã QA xong + còn lại + cần thử lại. Đọc lại file thay vì
    ghi đè bằng bản đọc lúc bắt đầu: lượt QA khác (nút bấm / lượt kiểm tra) có thể đã thêm ticket trong lúc chạy.
    done = {ticket: mốc bắt đầu QA}: chỉ bỏ ticket nếu nó vào hàng chờ TRƯỚC lúc bắt đầu QA. Ticket được thêm lại sau
    đó (autofix kết luận QA SAI → QA lại) phải giữ — trước đây bị trừ mất (SOAR-1014, SOAR-3004 18/11 không được QA lại)."""
    tickets, added = current if current is not None else _pending_read()
    started = done if isinstance(done, dict) else {t: "9" for t in done}
    drop = {t for t, st in started.items() if (added.get(t) or "") < st}
    return (set(tickets) | set(waiting)) - drop | set(remaining) | set(retry)


def save_pending(tickets, reason=""):
    with _PendingLock():
        _pending_write(tickets, reason, _pending_read()[1])


def save_merged_pending(waiting, done, remaining, retry, reason=""):
    with _PendingLock():
        cur = _pending_read()
        _pending_write(_merged_pending(waiting, done, remaining, retry, cur), reason, cur[1])


def fe_contains(acfg, fe_version, fe_commits):
    """Bản FE đang chạy (commit "update version X" trên dev-ss) đã chứa các commit sửa chưa. None = không xác định."""
    if not fe_version:
        return None
    repo = acfg["fe_repo"]
    tag = git_lines(repo, "log", "-1", "--format=%H", "-F", "--grep=update version %s" % fe_version,
                    "origin/" + acfg["fe_upstream"])
    if not tag:
        tag = git_lines(repo, "log", "-1", "--format=%H", "-F", "--grep=%s" % fe_version, "--grep=version",
                        "--all-match", "origin/" + acfg["fe_upstream"])
    if not tag:
        return None
    return all(subprocess.run(["git", "merge-base", "--is-ancestor", h, tag[0]], cwd=repo).returncode == 0
               for h in fe_commits)


def fail_count(display_id, delta=None):
    """Số lần QA server KHÔNG ĐẠT liên tiếp của ticket; delta=None đọc, 0 đặt lại, 1 tăng."""
    try:
        with open(FAIL_COUNT, encoding="utf-8") as f:
            counts = json.load(f)
    except (OSError, ValueError):
        counts = {}
    if delta is not None:
        counts[display_id] = 0 if delta == 0 else counts.get(display_id, 0) + delta
        with open(FAIL_COUNT, "w", encoding="utf-8") as f:
            json.dump(counts, f, indent=1)
    return counts.get(display_id, 0)


def deploy_check(acfg, dcfg, commits, path):
    """
    Ghi deploy-check.md cạnh qa.md: bản đang chạy trên server và từng commit sửa đã có trong bản đó chưa — để Claude
    kiểm chứng QA_FAIL dựa trên sự thật, không đoán "server chưa có bản sửa".
    """
    fp = fingerprint(dcfg)
    lines = ["# Bản đang chạy trên server 86 lúc QA", "",
             "- FE: `%s`" % fp.get("fe"), "- BE image: `%s` (container khởi động %s)" % (fp.get("be"), fp.get("be_started")),
             "", "## Commit sửa của ticket có trong bản đang chạy không", ""]
    release = "origin/" + dcfg["be_release_branch"]
    for label, repo, hashes in commits:
        for h in hashes:
            cr = next((r for r in acfg.get("custom_deploy") or [] if r["label"] == label), None)
            if cr:
                inside = custom_contains(acfg, cr, [h])
                how = "so với commit đã deploy gần nhất của %s (%s)" % (label, cr["deploy_ref"])
            elif label == "FE":
                inside = fe_contains(acfg, fp.get("fe"), [h])
                how = "so với commit `update version %s` trên %s" % (fp.get("fe"), acfg["fe_upstream"])
            else:
                try:
                    with open(os.path.join(os.path.expanduser(acfg["root"]), "be-images.json"), encoding="utf-8") as f:
                        src = json.load(f).get(fp.get("be") or "")
                except (OSError, ValueError):
                    src = None
                if src:
                    inside = subprocess.run(["git", "merge-base", "--is-ancestor", h, src], cwd=repo).returncode == 0
                    how = "image `%s` build từ commit `%s`" % (fp.get("be"), src[:9])
                else:
                    af.run(["git", "fetch", "-q", "origin", dcfg["be_release_branch"]], cwd=repo, check=False)
                    inside = None if subprocess.run(["git", "merge-base", "--is-ancestor", h, release],
                                                    cwd=repo).returncode == 0 else False
                    how = ("không rõ image `%s` build từ commit nào (không do deploy_qa build); nhánh %s %s commit này"
                           % (fp.get("be"), dcfg["be_release_branch"], "đã có" if inside is None else "CHƯA có"))
            word = "CÓ" if inside else ("KHÔNG RÕ" if inside is None else "CHƯA")
            lines.append("- %s `%s`: **%s** — %s" % (label, h[:9], word, how))
    lines += ["", "## Công cụ QA", "",
              "Gemini gọi API qua `soar_api.py`; mỗi kết quả request trong qa-rounds.jsonl bắt đầu bằng dòng mô tả đúng",
              "thứ đã gửi (vd `(công cụ đã gửi trường file: filename=\"…\", N byte)`). So request THỰC GỬI với ý định của",
              "QA: nếu công cụ gửi khác (tên / nội dung / tham số bị đổi) thì lỗi ở công cụ QA, không phải ở code."]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def handle_fail(api, acfg, dcfg, wp, display_id, qa_path, qa_text, commits=()):
    """QA KHÔNG ĐẠT: giao Claude kiểm chứng + sửa (chạy nền, xếp hàng chung autofix), hoặc UNREVIEWED nếu quá số lần."""
    try:
        deploy_check(acfg, dcfg, commits, os.path.join(os.path.dirname(qa_path), "deploy-check.md"))
    except Exception as ex:  # noqa: BLE001 — thiếu thông tin này vẫn giao Claude
        log("deploy-check lỗi: %s" % ex)
        qa_issues.record("deploy_check_error", "deploy-check lỗi: %s" % ex, ticket=display_id,
                         path=os.path.dirname(qa_path))
    n = fail_count(display_id, 1)
    if n <= dcfg["qa_fail_autofix_max"]:
        log_path = os.path.join(os.path.dirname(qa_path), "autofix.log")
        how, _ = runstate.spawn_detached(
            [sys.executable, AUTOFIX, "--wp", str(wp["id"]), "--event", "QA_FAIL", "--qa-report", qa_path], log_path,
            cwd=os.path.dirname(AUTOFIX), unit="op-autofix-%s" % display_id)
        log("%s: autofix QA_FAIL chạy nền (%s)" % (display_id, how))
        return " → Claude đang kiểm chứng + sửa (lần %d/%d)" % (n, dcfg["qa_fail_autofix_max"])
    reason = "## Cần quyết định\nQA tự động trên server test KHÔNG ĐẠT / KHÔNG TỰ TEST ĐƯỢC %d lần liên tiếp " \
             "(autofix đã kiểm chứng / sửa lại %d lần). Cần người xem.\n\n%s" % (
                 n, n - 1, af.report_section(qa_text, "Kết quả")[:3000])
    af.mark_for_review(api, wp["id"], acfg["review_status_id"], reason, os.path.basename(os.path.dirname(qa_path)))
    return " → quá %d lần, đã chuyển UNREVIEWED" % dcfg["qa_fail_autofix_max"]


# ---- Kiểm tra lại kết luận ĐẠT (sau sự cố SOAR-2896: Gemini gặp HTTP 500 vẫn kết luận ĐẠT) ----------------------
API_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "UPLOAD")
_REQ_HEAD = re.compile(r"(?:\A|\n\n)## (?:\[([^\]\n]{1,80})\] )?(GET|POST|PUT|PATCH|DELETE|UPLOAD|SEARCH|API|UI|WAIT) ?([^\n]*)")
_HTTP_LINE = re.compile(r"^HTTP (\d{3})\b", re.M)


def _excerpt(text, limit=600):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + " …"


def qa_requests_from_md(text):
    """Các request ghi trong mục "## Toàn bộ request" của qa.md (Gemini) → [{method, target, account, status, out}]."""
    i = text.rfind("\n## Toàn bộ request\n")
    if i < 0:
        return []
    body = text[i + len("\n## Toàn bộ request\n"):]
    heads = list(_REQ_HEAD.finditer(body))
    out = []
    for n, m in enumerate(heads):
        block = body[m.end():heads[n + 1].start() if n + 1 < len(heads) else len(body)]
        a, b = block.find("```\n"), block.rfind("\n```")
        resp = block[a + 4:b] if 0 <= a < b else block
        target = m.group(3).split(" body: ")[0].strip()
        st = _HTTP_LINE.search(resp) if m.group(2) in API_METHODS else None
        out.append({"method": m.group(2), "target": target, "account": m.group(1) or "",
                    "status": int(st.group(1)) if st else None, "out": resp})
    return out


def qa_requests_from_claude(path):
    """QA bằng Claude: request soar_api.py / ui_check.py lấy từ claude.jsonl (stream-json) — không tin qa.md tự viết."""
    if not os.path.exists(path):
        return []
    uses, results = {}, {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                msg = json.loads(line).get("message") or {}
            except (ValueError, AttributeError):
                continue
            # Sự kiện "system" (vd subtype permission_denied của CLI mới) có message là chuỗi → bỏ qua.
            content = msg.get("content") if isinstance(msg, dict) else None
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use" and c.get("name") == "Bash":
                    uses[c.get("id")] = str((c.get("input") or {}).get("command") or "")
                elif c.get("type") == "tool_result":
                    r = c.get("content")
                    if isinstance(r, list):
                        r = "\n".join(str(x.get("text") or "") for x in r if isinstance(x, dict))
                    results[c.get("tool_use_id")] = str(r or "")
    out = []
    for uid, cmd in uses.items():
        if os.path.basename(SOAR_API) in cmd:
            try:
                args = shlex.split(cmd.split(os.path.basename(SOAR_API), 1)[1])
            except ValueError:
                args = cmd.split(os.path.basename(SOAR_API), 1)[1].split()
            pos, skip = [], False
            for a in args:
                if skip:
                    skip = False
                elif a in ("--as", "--password", "--header"):
                    skip = True
                elif a in ("|", "&&", ";", "||"):
                    break
                elif not a.startswith("--"):
                    pos.append(a)
            method, target = (pos + ["GET", ""])[:2] if pos else ("", "")
        elif os.path.basename(UI_CHECK) in cmd:
            method, target = "UI", "/"
        else:
            continue
        resp = results.get(uid, "")
        codes = [int(x) for x in _HTTP_LINE.findall(resp)] if method.upper() in API_METHODS else []
        # một lệnh Bash có thể gọi nhiều request (&&): lấy mã lỗi nặng nhất để không bỏ sót 5xx
        out.append({"method": method.upper(), "target": target, "account": "",
                    "status": max(codes) if codes else None, "out": resp})
    return out


def be_tokens(diff_text):
    """Phần BE có bị sửa không + từ khoá tính năng (vd "correlation", "correlation-rule") từ đường dẫn file Java (không
    tính test) trong các mục "# BE <hash>" của diff.md. Trả (có BE, tập từ khoá)."""
    generic = {"impl", "service", "services", "dto", "request", "response", "entity", "entities", "repository",
               "repositories", "controller", "controllers", "config", "configuration", "util", "utils", "common",
               "model", "models", "mapper", "mappers", "java", "main", "src", "com", "soar", "cyai", "exception",
               "exceptions", "job", "jobs", "enums", "enum", "constant", "constants", "security", "advice", "api",
               "v1", "v2", "domain", "core", "base", "helper", "helpers", "scheduler", "client", "resources",
               "facade", "facades", "manager", "managers", "component", "components"}
    suffix = re.compile(r"(FacadeServiceImpl|FacadeService|Facade|ServiceImpl|Service|ControllerImpl|Controller|"
                        r"Request|Response|Repository|Repo|Entity|Dto|DTO|Mapper|Impl|Processor|Matcher|Job|Config|"
                        r"Helper|Utils?|Handler|Listener|Converter|Validator|Spec|Specification|Manager|Component|Exceptions?)+$")
    touched, tokens = False, set()
    section = None
    for line in diff_text.splitlines():
        m = re.match(r"^# (\S+) [0-9a-f]{7,40}\s*$", line)
        if m:
            section = m.group(1)
            continue
        if section != "BE":
            continue
        # Đường dẫn API thật trong code bị sửa (@RequestMapping("/api/v1/histories"), @GetMapping("{id}/histories")…):
        # bằng chứng chắc hơn tên class, vì tên class (TenancyFacadeServiceImpl) không bao giờ nằm trong URL.
        for mp in re.finditer(r"@(?:Request|Get|Post|Put|Delete|Patch)Mapping\s*\(\s*(?:value\s*=\s*|path\s*=\s*)?"
                              r"[\"']([^\"']+)[\"']", line):
            tokens.add("/" + mp.group(1).strip("/").lower())
        m = re.match(r"^diff --git a/(\S+) b/", line)
        if not m:
            continue
        path = m.group(1)
        if "/test/" in path or "/src/test/" in path:
            continue  # chỉ sửa unit test → không đổi hành vi BE, không đòi bằng chứng BE chạy
        touched = True
        if not path.endswith(".java"):
            continue
        parts = path.split("/")
        name = suffix.sub("", parts[-1][:-5])
        if len(name) >= 4:
            tokens.add(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", name).lower())
        dirs = parts[parts.index("java") + 1:-1] if "java" in parts else parts[:-1]
        pkg = next((d.lower() for d in reversed(dirs) if d.lower() not in generic), None)
        if pkg and len(pkg) >= 4:
            tokens.add(pkg.replace("_", "-"))
    return touched, tokens


def be_changed_code(diff_text):
    """(tên class Java main bị sửa, tên hàm bị sửa) trong các mục "# BE" của diff.md — cho be_api.related_endpoints."""
    classes, methods, section, fname = set(), set(), None, ""
    sig = re.compile(r"(?:public|protected|private|default|static|\bvoid\b|>)\s[\w<>\[\], ?.]*?\b([a-z]\w+)\s*\(")
    for line in diff_text.splitlines():
        m = re.match(r"^# (\S+) [0-9a-f]{7,40}\s*$", line)
        if m:
            section = m.group(1)
            continue
        if section != "BE":
            continue
        m = re.match(r"^diff --git a/(\S+) b/", line)
        if m:
            fname = m.group(1)
            if fname.endswith(".java") and "/src/main/java/" in fname:
                classes.add(os.path.basename(fname)[:-5])
            continue
        if not fname.endswith(".java") or "/src/main/java/" not in fname:
            continue
        if line.startswith("@@"):
            ctx = line.split("@@")[-1]
            m = sig.search(ctx)
            if m:
                methods.add(m.group(1))
        elif line.startswith("+") and not line.startswith("+++"):
            m = sig.search(line)
            if m:
                methods.add(m.group(1))
    return classes, methods


def be_related_endpoints(dcfg, diff_text):
    """Endpoint chạy qua code BE đã sửa (be_api, theo nhánh deploy). [] khi không có repo BE / lỗi."""
    repo, ref = _be_api_ctx(dcfg)
    if not repo:
        return []
    classes, methods = be_changed_code(diff_text)
    if not classes:
        return []
    try:
        import be_api
        return be_api.related_endpoints(repo, classes, ref, methods=methods)
    except Exception as ex:  # noqa: BLE001 — chỉ là bằng chứng phụ, lỗi thì dùng cách so từ khoá
        log("be_api related_endpoints lỗi: %s" % ex)
        return []


def be_added_literals(diff_text):
    """Chuỗi mà diff BE THÊM vào: mã lỗi UPPER_SNAKE trong chuỗi Java, giá trị câu thông báo trong messages*.properties.
    Response chứa chuỗi này ⇒ chắc chắn BE đang chạy bản sửa (dùng cho ticket mà kết quả đúng là 4xx — SOAR-2999)."""
    out, section, fname = set(), None, ""
    for line in diff_text.splitlines():
        m = re.match(r"^# (\S+) [0-9a-f]{7,40}\s*$", line)
        if m:
            section = m.group(1)
            continue
        if section != "BE":
            continue
        m = re.match(r"^diff --git a/(\S+) b/", line)
        if m:
            fname = m.group(1)
            continue
        if not line.startswith("+") or line.startswith("+++") or "/src/test/" in fname:
            continue
        if fname.endswith(".java"):
            for lit in re.findall(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"', line):
                if len(lit) >= 8:
                    out.add(lit)
        elif re.search(r"messages[^/]*\.properties$", fname) and "=" in line:
            val = line[1:].split("=", 1)[1].strip()
            if "\\u" in val:
                try:
                    val = val.encode("latin-1", "backslashreplace").decode("unicode_escape")
                except (UnicodeError, ValueError):
                    pass
            val = re.split(r"\{\d+\}", val)[0].strip()  # bỏ phần tham số {0}
            if len(val) >= 12:
                out.add(val)
    return out


def _stem(w):
    """Gốc từ thô để so số ít / số nhiều: tenancies→tenanc(y), histories→histor(y), rules→rule, cases→case."""
    w = w.lower()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("sses") or w.endswith("xes") or w.endswith("ches") or w.endswith("shes"):
        return w[:-2]  # processes→process, boxes→box
    if w.endswith("ses") and len(w) > 4:
        return w[:-1]  # cases→case, licenses→license, responses→response (trước đây cases→cas: /cases không khớp "case")
    if w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        return w[:-1]
    return w


def _related(target, tokens):
    """URL request có liên quan tới phần BE bị sửa không. tokens gồm: đường dẫn API ("/api/v1/histories",
    "{id}/histories" — khớp theo đoạn, {x} là ký tự đại diện) và từ khoá tên class / package ("tenancy",
    "common-history") — khớp theo gốc từ với từng đoạn URL, nên "tenancy" khớp /tenancies/, "history" khớp /histories."""
    if not tokens:
        return True
    path = target.split("?")[0].lower().replace("_", "-")
    segs = [x for x in path.split("/") if x]
    stems = [_stem(x) for x in segs]
    for k in tokens:
        if k.startswith("/"):
            want = [x for x in k.split("/") if x]
            for i in range(len(segs) - len(want) + 1):
                if all(w.startswith("{") or w == segs[i + j] or _stem(w) == stems[i + j] for j, w in enumerate(want)):
                    return True
            continue
        words = [w for w in k.split("-") if len(w) >= 4]
        if not words:
            continue
        if any(all(_stem(w) == st or (len(w) >= 5 and _stem(w) in st) for w in words) for st in stems):
            return True  # cả cụm nằm trong một đoạn URL (correlation-rule ↔ /correlation-rules)
        if all(any(_stem(w) == st or (len(w) >= 5 and _stem(w) in st) for st in stems) for w in words[-1:]):
            return True  # từ cuối cùng (danh từ chính: history của common-history) khớp một đoạn URL
        # Từ của từ khoá trùng một từ trong đoạn URL ghép gạch nối: user ↔ /export-user-implement (SOAR-940),
        # forgot-password-otp-invalid ↔ /forgot-password (SOAR-965).
        sub = {_stem(x) for sg in segs for x in sg.split("-") if len(x) >= 4}
        kw = {_stem(w) for w in words}
        if kw & sub and (len(words) == 1 or len(kw & sub) >= 2 or words[-1:] and _stem(words[-1]) in sub):
            return True
        # Tên class ghép nhiều từ nhưng URL viết liền: HealthCheckAlert → health-check-alert ↔ /healthchecks/
        for n in range(len(words), 0, -1):
            joined = "".join(words[:n])
            if len(joined) >= 8 and any(_stem(joined) == st or joined in st for st in stems):
                return True
    return False


def ticket_api_paths(qa_dir):
    """Đường dẫn /api/... tester ghi trong ticket (mô tả / comment) — ticket nêu endpoint nào thì request 2xx trên
    endpoint đó là bằng chứng BE chạy, kể cả khi tên class trong commit không gợi ra URL."""
    path = os.path.join(qa_dir, "ticket", "ticket.md")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return set()
    out = set()
    skip = {"auth", "login", "logout", "otp", "validate-otp", "token", "refresh", "me", "health", "version"}
    for m in re.finditer(r"(/api/v\d+/[A-Za-z0-9_{}./-]+)", text):
        p = re.sub(r"\{[^}]*\}", "{id}", m.group(1).rstrip("./-").lower())
        # Ticket ghi id cụ thể (báo cáo 153, tệp 9ea1a536-…) nhưng QA tự tạo dữ liệu mới → so theo mẫu đường dẫn.
        segs = ["{id}" if re.fullmatch(r"\d+|[0-9a-f]{8}(-[0-9a-f]*)*|[0-9a-f]{16,}", x) else x for x in p.split("/")]
        p = "/".join(segs)
        # Bỏ: bước đăng nhập / OTP (ticket nào cũng ghi, 200 ở đó không chứng minh gì), link OpenProject (/api/v3/...).
        if p.count("/") < 3 or p.startswith("/api/v3/") or skip & set(segs):
            continue
        out.add(p)
    return out


def be_log_errors(dcfg, start, end, limit=20, width=300):
    """Đọc (chỉ đọc) log container BE trên server trong khoảng [start, end] (epoch giây). Trả (dòng lỗi, ghi chú).
    Chỉ tính ERROR trên luồng xử lý request (qa_be_log_threads) hoặc lỗi SQL ở mọi luồng; bỏ dòng khớp qa_be_log_ignore.
    Đọc log lỗi → ([], ghi chú), không làm hỏng QA."""
    since, until = int(start) - 5, int(end) + 30
    cmd = ("docker logs --timestamps --since %d --until %d %s 2>&1 | grep -E -A4 "
           "' ERROR |Exception|does not exist|Error response from daemon' | head -n 4000") % (
              since, until, shlex.quote(dcfg["be_container"]))
    try:
        out = remote(dcfg, cmd, timeout=120)
    except Exception as ex:  # noqa: BLE001 — lỗi đọc log không được làm hỏng QA
        msg = (str(ex).strip().splitlines() or [type(ex).__name__])[0]
        return [], "không đọc được log BE (%s)" % msg[:200]
    if "Error response from daemon" in out:
        return [], "không đọc được log BE: %s" % out.strip().splitlines()[0][:200]
    return parse_be_log(out, since, until, dcfg, limit, width), ""


def parse_be_log(out, since, until, dcfg=None, limit=20, width=300):
    """Lọc output `docker logs --timestamps` (đã grep) → các dòng lỗi BE (đã bỏ trùng, cắt ngắn)."""
    dcfg = dcfg or {}
    thread_rx = re.compile(dcfg.get("qa_be_log_threads") or r"exec-\d+")
    ignore = [re.compile(x) for x in dcfg.get("qa_be_log_ignore") or []]
    strong = re.compile(r"does not exist|SQLGrammarException|PSQLException|BadSqlGrammarException|"
                        r"DataIntegrityViolationException|LazyInitializationException")
    head_rx = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+\S*\s+(ERROR|WARN|INFO|DEBUG|TRACE)\s+\d+\s+---\s+(?:\[[^\]]*\]\s+)?"
                         r"\[\s*([^\]]*)\]")
    lo = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(since))  # docker --timestamps ghi giờ UTC
    hi = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(until))
    entries, cur = [], None
    for line in out.splitlines():
        if line == "--":
            cur = None
            continue
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\S*Z (.*)$", line)
        ts, rest = (m.group(1), m.group(2)) if m else (None, line)
        if ts and not lo <= ts <= hi:  # ngoài khoảng thời gian QA
            cur = None
            continue
        h = head_rx.match(rest)
        if h:
            cur = {"level": h.group(1), "thread": h.group(2).strip(), "lines": [rest.strip()]}
            entries.append(cur)
        elif cur is not None:
            if not re.match(r"^\s*(at |\.\.\. \d+ more)", rest):
                cur["lines"].append(rest.strip())
        elif strong.search(rest):  # dòng ngoại lệ lẻ (không thấy dòng đầu) — chỉ tính lỗi SQL
            entries.append({"level": "ERROR", "thread": "?", "lines": [rest.strip()]})
    picked, seen = [], set()
    for e in entries:
        text = "\n".join(e["lines"])
        if e["level"] != "ERROR" or any(rx.search(text) for rx in ignore):
            continue
        if not (thread_rx.search(e["thread"]) or strong.search(text)):
            continue
        for ln in e["lines"][:3]:
            key = re.sub(r"\d+", "#", re.sub(r"^\S+\s+(ERROR|WARN)\s+\d+\s+---\s+(\[[^\]]*\]\s+)?\[[^\]]*\]", "", ln))
            if not ln or key in seen:
                continue
            seen.add(key)
            picked.append(ln if len(ln) <= width else ln[:width] + " …")
    if len(picked) > limit:
        picked = picked[:limit] + ["… (còn %d dòng lỗi khác)" % (len(picked) - limit)]
    return picked


def _prepend_section(text, heading, add):
    """Chèn `add` vào đầu mục "## <heading>" của qa.md (chưa có mục thì tạo ngay sau dòng kết luận)."""
    m = re.search(r"^##\s*" + re.escape(heading) + r"[^\n]*\n", text, re.M)
    if m:
        return text[:m.end()] + add + text[m.end():]
    first = text.index("\n") + 1 if "\n" in text else len(text)
    return text[:first] + "\n## %s\n%s" % (heading, add) + text[first:]


def _set_verdict(text, verdict, why, evidence):
    """Ghi đè kết luận trong qa.md: dòng đầu, chèn lý do vào đầu mục Kết quả và bằng chứng vào đầu mục Bằng chứng."""
    old = re.match(r"QA:\s*([^\n]*)", text)
    text = re.sub(r"\AQA:[^\n]*", "QA: %s" % verdict, text, count=1) if old else "QA: %s\n\n%s" % (verdict, text)
    text = _prepend_section(text, "Kết quả", "**[Kiểm tra tự động sau QA] Hạ kết luận %s → %s:** %s\n\n" % (
        old.group(1).strip() if old else "?", verdict, why))
    return _prepend_section(text, "Bằng chứng", evidence + "\n\n") if evidence else text


def verify_pass(text, qa_dir, dcfg=None, start=None, end=None, read_log=None):
    """Kiểm tra lại qa.md có kết luận ĐẠT (cả Gemini lẫn Claude), trước mọi comment / chuyển người trên OpenProject:
    1. Có request API trả HTTP 5xx trong lần QA → KHÔNG ĐẠT (502-504 tạm thời đã được soar_call thử lại; còn lại là lỗi).
    2. Log BE trong lúc QA có lỗi (ERROR / SQL) → KHÔNG ĐẠT ("lỗi BE trong lúc QA" — QA song song nhiều ticket dùng
       chung khoảng thời gian nên không chắc do ticket này, vẫn chặn ĐẠT).
    3. Bản sửa có phần BE mà không có request API (không phải SEARCH / UI) nào trả 2xx liên quan tính năng → KHÔNG TỰ
       TEST ĐƯỢC (chỉ thấy mã FE, chưa chứng minh BE chạy).
    read_log(start, end) → (dòng lỗi, ghi chú) — mặc định be_log_errors trên server. Trả (text mới, [lý do]) — không đổi
    gì thì [] ."""
    dcfg = dcfg or {}
    if not re.match(r"QA:\s*ĐẠT\b", text):
        return text, []
    reqs = qa_requests_from_md(text) + qa_requests_from_claude(os.path.join(qa_dir, "claude.jsonl"))
    reasons, verdict, why, evidence = [], None, [], []
    bad = [r for r in reqs if r["method"] in API_METHODS and r["status"] and r["status"] >= 500]
    if bad:
        verdict = "KHÔNG ĐẠT"
        reasons.append("HTTP 5xx")
        why.append("trong lần QA có %d request API trả HTTP 5xx (lỗi server) — QA không được kết luận ĐẠT." % len(bad))
        evidence.append("Request lỗi server (HTTP 5xx) trong lần QA này:\n" + "\n".join(
            "- `%s%s %s` → HTTP %s\n```\n%s\n```" % ("[%s] " % r["account"] if r["account"] else "", r["method"],
                                                   r["target"][:200], r["status"], _excerpt(r["out"]))
            for r in bad[:5]))
    if dcfg.get("qa_be_log_check", True) and start and (read_log or dcfg.get("host")):
        lines, note = (read_log or (lambda s, e: be_log_errors(dcfg, s, e)))(start, end or time.time())
        if lines:
            verdict = "KHÔNG ĐẠT"
            reasons.append("lỗi log BE")
            why.append("log BE (container %s) có lỗi trong lúc QA (có thể do ticket QA song song khác, nhưng vẫn chặn "
                       "ĐẠT tới khi người / autofix kiểm chứng)." % dcfg.get("be_container", "BE"))
            evidence.append("Lỗi BE trong lúc QA (docker logs %s, %s → %s):\n```\n%s\n```" % (
                dcfg.get("be_container", "BE"), datetime.fromtimestamp(start).strftime("%H:%M:%S"),
                datetime.fromtimestamp(end or time.time()).strftime("%H:%M:%S"), "\n".join(lines)))
        elif note:
            log("%s: %s — bỏ qua kiểm tra log BE" % (os.path.basename(qa_dir), note))
            qa_issues.record("be_log_unreadable", note, ticket=(re.match(r"[A-Z]+-\d+", os.path.basename(qa_dir)) or
                                                                 [None])[0], path=qa_dir)
            text = _prepend_section(text, "Ghi chú", "_Kiểm tra log BE sau QA: %s_\n\n" % note)
    diff_path = os.path.join(qa_dir, "diff.md")
    diff_text = ""
    if os.path.exists(diff_path):
        with open(diff_path, encoding="utf-8", errors="replace") as f:
            diff_text = f.read()
    has_be, tokens = be_tokens(diff_text)
    tokens |= ticket_api_paths(qa_dir)
    if has_be and not verdict:
        eps = be_related_endpoints(dcfg, diff_text)
        if eps:
            import be_api

        def related(target):
            # endpoint thật chạy qua code đã sửa (be_api) HOẶC so từ khoá tên class / đường dẫn ticket như trước
            return _related(target, tokens) or any(be_api.path_matches(e["path"], target) for e in eps)
        ok = [r for r in reqs if r["method"] in API_METHODS and r["status"] and 200 <= r["status"] < 300
              and "/api/" in r["target"] and related(r["target"])]
        if not ok:
            # Bản sửa là validate / câu thông báo lỗi: response 4xx (trừ 401/403) chứa chuỗi diff BE vừa thêm cũng là
            # bằng chứng BE chạy bản sửa (SOAR-2999: 400 CASE_IDS_REQUIRED).
            lits = be_added_literals(diff_text)
            ok = [r for r in reqs if r["method"] in API_METHODS and r["status"] and 400 <= r["status"] < 500
                  and r["status"] not in (401, 403) and "/api/" in r["target"]
                  and any(x in (r["out"] or "") for x in lits)]
        if not ok:
            verdict = "KHÔNG TỰ TEST ĐƯỢC"
            reasons.append("BE chưa có bằng chứng")
            why.append("bản sửa có phần BE nhưng lần QA không có request API nào (ngoài SEARCH mã FE / thao tác UI) "
                       "trả 2xx liên quan tính năng%s — chưa chứng minh BE chạy đúng." % (
                           " (%s)" % ", ".join(sorted(tokens)[:6]) if tokens else ""))
    if not verdict and time_based(diff_text, qa_dir) and not qa_waited(reqs, qa_dir):
        verdict = "KHÔNG TỰ TEST ĐƯỢC"
        reasons.append("chưa chờ tới mốc thời gian")
        why.append("bản sửa thuộc luồng chạy theo mốc thời gian (cảnh báo / leo thang SLA, job hẹn giờ) nhưng lần QA không "
                   "tạo dữ liệu rồi chờ tới mốc (wait_minutes) để xem kết quả thật — đọc lại dữ liệu sẵn có / \"không thấy "
                   "thông báo\" không chứng minh được bản sửa (SOAR-1497).")
    if not verdict:
        return text, []
    return _set_verdict(text, verdict, " ".join(why), "\n\n".join(evidence)), reasons


TIME_CODE_RX = re.compile(r"quartz|scheduleJob|JobDetail|TriggerBuilder|@Scheduled|cron|Escalation|SlaWarning|"
                          r"sla[._-]?warning|SlaJob|WarningJob", re.I)
TIME_TICKET_RX = re.compile(r"\bSLA\b|cảnh báo|leo thang|hẹn giờ|lịch chạy|định kỳ|hết hạn|quá hạn|tới hạn", re.I)


def time_based(diff_text, qa_dir):
    """Bản sửa BE thuộc luồng chạy theo mốc thời gian VÀ ticket nói về SLA / cảnh báo / hẹn giờ → chỉ test được bằng
    cách tạo dữ liệu rồi chờ tới mốc. Chỉ xét file main (bỏ test) của các mục "# BE …" trong diff.md."""
    code, section = [], None
    for chunk in re.split(r"(?m)^(?=# \S+ [0-9a-f]{7,40}\s*$|diff --git )", diff_text or ""):
        m = re.match(r"# (\S+) [0-9a-f]{7,40}\s*$", chunk.split("\n", 1)[0])
        if m:
            section = m.group(1)
            continue
        if section == "BE" and chunk.startswith("diff --git") and "/src/test/" not in chunk.split("\n", 1)[0]:
            code.append(chunk)
    if not code or not TIME_CODE_RX.search("\n".join(code)):
        return False
    try:
        with open(os.path.join(qa_dir, "ticket", "ticket.md"), encoding="utf-8", errors="replace") as f:
            head = f.read()[:6000]  # tiêu đề + mô tả (lịch sử phía sau có thể nhắc SLA ngẫu nhiên)
    except OSError:
        return False
    return bool(TIME_TICKET_RX.search(head))


def qa_waited(reqs, qa_dir):
    """Lần QA có chờ tới mốc không: Gemini có mục WAIT; Claude QA có lệnh sleep ≥ 60 giây."""
    if any(r["method"] == "WAIT" for r in reqs):
        return True
    path = os.path.join(qa_dir, "claude.jsonl")
    if os.path.exists(path):
        with open(path, encoding="utf-8", errors="replace") as f:
            for m in re.finditer(r"\bsleep\s+(\d+)", f.read()):
                if int(m.group(1)) >= 60:
                    return True
    return False


def _psql_cmd(dcfg, sql):
    return "docker exec -i %s psql -U postgres -d %s -AtX -v ON_ERROR_STOP=1 -c %s" % (
        shlex.quote(dcfg.get("qa_db_container") or "postgres_soar"), shlex.quote(dcfg.get("qa_db_name") or "soar_ss"),
        shlex.quote(sql))


def config_snapshot(dcfg, run=None):
    """{bảng: {id: hàng(dict)}} của các bảng cấu hình (qa_restore_tables). Lỗi → None (không chặn QA)."""
    run = run or (lambda cmd: remote(dcfg, cmd, timeout=60))
    snap = {}
    for table in dcfg.get("qa_restore_tables") or []:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
            continue
        try:
            out = run(_psql_cmd(dcfg, "select coalesce(json_agg(t), '[]') from %s t" % table)).strip()
            snap[table] = {str(r["id"]): r for r in json.loads(out[out.index("["):])}
        except Exception as ex:  # noqa: BLE001
            log("chụp cấu hình %s lỗi: %s" % (table, ex))
            return None
    return snap


def config_restore_sql(before, after):
    """Lệnh SQL trả các cột QA đã đổi về giá trị trước QA + danh sách thay đổi [(bảng, id, cột, cũ, mới)].
    Chỉ hàng có ở cả hai lần chụp (hàng QA tạo / xoá: không đụng)."""
    stmts, changes = [], []
    for table, rows in (before or {}).items():
        for rid, old in rows.items():
            new = ((after or {}).get(table) or {}).get(rid)
            if new is None:
                continue
            cols = sorted(c for c in old if c != "id" and old.get(c) != new.get(c)
                          and re.fullmatch(r"[a-z_][a-z0-9_]*", c))
            if not cols:
                continue
            changes += [(table, rid, c, old.get(c), new.get(c)) for c in cols]
            rec = json.dumps({c: old.get(c) for c in cols + ["id"]}, ensure_ascii=False).replace("$q$", "")
            stmts.append("update %s g set %s from json_populate_record(null::%s, $q$%s$q$) r where g.id = r.id;" % (
                table, ", ".join("%s = r.%s" % (c, c) for c in cols), table, rec))
    return "\n".join(stmts), changes


def restore_config(dcfg, before, display_id, deployed, qa_dir, run=None):
    """Sau QA: cấu hình chung bị QA đổi → trả lại như trước, ghi qa_issues + log."""
    if not before:
        return []
    run = run or (lambda cmd: remote(dcfg, cmd, timeout=60))
    after = config_snapshot(dcfg, run)
    if after is None:
        return []
    sql, changes = config_restore_sql(before, after)
    if not changes:
        return []
    desc = ", ".join("%s#%s.%s %s→%s (trả %s)" % (t, i, c, json.dumps(o), json.dumps(n), json.dumps(o))
                     for t, i, c, o, n in changes)[:1500]
    try:
        run(_psql_cmd(dcfg, "begin;\n%s\ncommit;" % sql))
        log("%s: QA đã đổi cấu hình chung → đã trả lại: %s" % (display_id, desc))
        qa_issues.record("qa_config_restored", desc, ticket=display_id, path=qa_dir, build=deployed)
    except Exception as ex:  # noqa: BLE001
        log("%s: QA đổi cấu hình chung, TRẢ LẠI LỖI (%s): %s" % (display_id, ex, desc))
        qa_issues.record("qa_config_restore_failed", "%s — %s" % (ex, desc), ticket=display_id, path=qa_dir,
                         build=deployed)
        notify("[QA SERVER] %s" % display_id, "QA đổi cấu hình chung server test, trả lại LỖI: %s" % desc)
    return changes


def qa_ticket(api, cfg, acfg, dcfg, me_id, display_id, commits, deployed, guard=None, fix_missing=None):
    """Bọc _qa_ticket: ghi thời gian QA trên server lên ticket (Testing). Một ticket chỉ một lượt QA cùng lúc."""
    lk = open(runstate.ticket_lock_path(acfg["root"], display_id), "a")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lk.close()
        log("%s: đang được QA ở lượt khác — bỏ qua" % display_id)
        return "", ""
    before = config_snapshot(dcfg)
    try:
        t0 = time.time()
        verdict, path = _qa_ticket(api, cfg, acfg, dcfg, me_id, display_id, commits, deployed, guard, fix_missing)
    finally:
        try:
            restore_config(dcfg, before, display_id, deployed, "")
        finally:
            lk.close()
    if verdict:  # "" = không phải ticket của mình / không ở trạng thái QA → không ghi
        af.log_time(api, dict(af.AUTOFIX_DEFAULTS, **acfg), display_id, time.time() - t0, "test",
                    "[QA tự động] %s QA trên server test (%s) — %s" % ("Gemini" if dcfg["qa_engine"] == "gemini" else "Claude", deployed, verdict[:120]))
    return verdict, path


def _qa_ticket(api, cfg, acfg, dcfg, me_id, display_id, commits, deployed, guard=None, fix_missing=None):
    """QA một ticket trên server. Trả (kết luận, đường dẫn qa.md)."""
    wp = api.get("/api/v3/work_packages/%s" % display_id)
    assignee = (wp["_links"].get("assignee") or {}).get("href", "")
    status_id = wp["_links"]["status"]["href"].rstrip("/").split("/")[-1]
    review = status_id in {str(x) for x in dcfg.get("qa_review_status_ids") or []}
    if not assignee.endswith("/%s" % me_id) or (status_id != str(acfg["resolved_status_id"]) and not review):
        log("%s: bỏ qua (không phải của mình / không ở Resolved / Review)" % display_id)
        return "", ""
    root = os.path.expanduser(acfg["root"])
    qa_dir = os.path.join(root, "%s-qa-%s" % (display_id, datetime.now().strftime("%m%d-%H%M")))
    os.makedirs(qa_dir, exist_ok=True)
    wp = af.fetch_ticket(api, wp["id"], os.path.join(qa_dir, "ticket"))
    with open(os.path.join(qa_dir, "diff.md"), "w", encoding="utf-8") as f:
        for label, repo, hashes in commits:
            for h in hashes:
                f.write("# %s %s\n\n```diff\n%s\n```\n\n" % (label, h[:8], af.run(["git", "show", h], cwd=repo,
                                                                                   check=False)[:40000]))
    notify("[QA SERVER] %s" % display_id, "Đang test trên server 86 (%s): %s" % (
        dcfg["qa_engine"], wp.get("subject", "")))
    qa_start = time.time()  # khoảng thời gian QA: đọc log BE sau khi xong (verify_pass)
    engine, engine_note = qa_engine_now(acfg, dcfg)
    if engine != dcfg["qa_engine"]:
        log("%s: %s" % (display_id, engine_note))
        qa_issues.record("qa_engine_switch", engine_note, ticket=display_id, path=qa_dir, build=deployed)
        dcfg = dict(dcfg, qa_engine=engine)
    if dcfg["qa_engine"] == "gemini":
        gemini_qa(acfg, dcfg, qa_dir, display_id, deployed, guard)
    else:
        prompt = QA_PROMPT.format(display_id=display_id, subject=wp.get("subject", ""), deployed=deployed,
                                  qa_dir=qa_dir, soar_api=SOAR_API, fe_url=dcfg["fe_url"], ui_check=UI_CHECK,
                                  ticket_accounts=", ".join(dcfg.get("qa_ticket_accounts") or []) or "trống — không dùng")
        prompt += "\n\n" + ANTI_FALSE_PASS
        if acfg.get("_qa_account"):
            prompt += ("\n\n# TÀI KHOẢN CỦA LƯỢT QA NÀY\nTài khoản QA mặc định của lượt này là `%s` (cùng quyền QA_superadmin, FULL "
                       "quyền). soar_api.py / ui_check.py tự dùng tài khoản này khi không truyền --as. KHÔNG dùng --as "
                       "QA_superadmin hay tài khoản QA_superadmin_NN khác: các lượt QA khác đang chạy song song bằng các "
                       "tài khoản đó, đăng nhập vào sẽ đá phiên của họ.\n" % acfg["_qa_account"])
        prompt += "\n# RULE TỪ CÁC LẦN QA SAI TRƯỚC (BẮT BUỘC TUÂN THEO)\n" + load_qa_rules()
        with open(os.path.join(qa_dir, "prompt.md"), "w", encoding="utf-8") as f:
            f.write(prompt)
        scope = "/" + qa_dir + "/**"
        cmd = [acfg["claude"], "-p", prompt, "--permission-mode", "dontAsk",
               "--max-budget-usd", str(acfg["max_budget_usd"]), "--output-format", "stream-json", "--verbose",
               "--allowedTools"] + QA_TOOLS + ["Edit(%s)" % scope, "Write(%s)" % scope] + \
              ["--disallowedTools"] + af.DISALLOWED_TOOLS
        if dcfg.get("qa_claude_model") or acfg.get("model"):
            cmd += ["--model", dcfg.get("qa_claude_model") or acfg["model"]]
        if dcfg.get("qa_claude_effort"):
            cmd += ["--effort", dcfg["qa_claude_effort"]]
        try:  # gói bị vô hiệu → tự chạy lại bằng gói khác
            af.claude_oneshot(acfg, cmd, os.path.join(qa_dir, "claude.jsonl"), os.path.join(qa_dir, "claude.err"),
                              prefer=acfg.get("_profile"), cwd=qa_dir)
        except RuntimeError as ex:
            log("%s: %s" % (display_id, ex))
            qa_issues.record("qa_engine_error", str(ex), ticket=display_id, path=qa_dir, build=deployed)
    path = os.path.join(qa_dir, "qa.md")
    text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    m = re.search(r"QA:\s*(KHÔNG RÕ YÊU CẦU|KHÔNG ĐẠT|ĐẠT|KHÔNG TỰ TEST ĐƯỢC)", text[:200])
    verdict = m.group(1) if m else "KHÔNG CÓ BÁO CÁO"
    if not m:
        qa_issues.record("qa_no_report", "QA không ghi báo cáo qa.md (%s)" % dcfg["qa_engine"], ticket=display_id,
                         path=qa_dir, build=deployed)
    # Server đổi trong lúc test → kết quả không đáng tin, không comment / không chuyển QA.
    change = guard() if guard else None
    if change:
        raise ServerChanged(change)
    now = api.get("/api/v3/work_packages/%s" % wp["id"])
    now_status = now["_links"]["status"]["href"].rstrip("/").split("/")[-1]
    if not (now["_links"].get("assignee") or {}).get("href", "").endswith("/%s" % me_id) or (
            now_status != str(acfg["resolved_status_id"]) and now_status not in
            {str(x) for x in dcfg.get("qa_review_status_ids") or []}):
        # Trong lúc QA, ticket đã được chuyển (vd lượt QA khác đã chuyển tester) → không comment / không giao Claude.
        msg = "QA xong (%s) nhưng ticket đã đổi người / trạng thái trong lúc QA — bỏ kết quả, không comment," \
              " không giao Claude" % verdict
        log("%s: %s" % (display_id, msg))
        inbox(cfg, "**QA SERVER BỎ KẾT QUẢ** %s — %s · %s" % (display_id, msg, path))
        return "", path
    review = now_status in {str(x) for x in dcfg.get("qa_review_status_ids") or []}  # trạng thái lúc có kết quả
    if verdict == "ĐẠT":
        # Kiểm tra lại trước khi comment / chuyển QA: HTTP 5xx, lỗi log BE, BE sửa mà không có request API 2xx.
        checked, reasons = verify_pass(text, qa_dir, dict(dcfg, _be_repo=acfg.get("be_repo")), qa_start, time.time())
        if reasons:
            shutil.copy(path, os.path.join(qa_dir, "qa-engine.md"))  # giữ bản gốc của Gemini / Claude để đối chiếu
            with open(path, "w", encoding="utf-8") as f:
                f.write(checked)
            text = checked
            verdict = re.match(r"QA:\s*(KHÔNG ĐẠT|KHÔNG TỰ TEST ĐƯỢC)", text).group(1)
            log("%s: QA kết luận ĐẠT nhưng %s → hạ thành %s" % (display_id, ", ".join(reasons), verdict))
            qa_issues.record("qa_false_pass", "QA kết luận ĐẠT nhưng %s → hạ thành %s" % (", ".join(reasons), verdict),
                             ticket=display_id, path=qa_dir, build=deployed, engine=dcfg["qa_engine"])
        elif checked != text:  # chỉ thêm ghi chú (vd không đọc được log BE)
            with open(path, "w", encoding="utf-8") as f:
                f.write(checked)
            text = checked
    if verdict == "ĐẠT":
        body = af.report_section(text, "Kết quả") or "Đã kiểm tra đạt."
        comment = "**[QA tự động] Đã deploy lên môi trường test (%s) và kiểm tra lại: ĐẠT** — %schuyển %s.\n\n%s" % (
            deployed, "chuyển Resolved, " if review else "", dcfg["qa_user_name"], af.for_tester(body)[:3000])
        comment += "\n".join(af.evidence_lines(api, wp["id"], text, qa_dir))
        af.op_write(api, "POST", "/api/v3/work_packages/%s/activities" % wp["id"], {"comment": {"raw": comment}})
        lock_version = api.get("/api/v3/work_packages/%s" % wp["id"])["lockVersion"]
        links = {"assignee": {"href": "/api/v3/users/%s" % dcfg["qa_user_id"]}}
        if review:  # ticket đang Review: QA đạt → Resolved
            links["status"] = {"href": "/api/v3/statuses/%s" % acfg["resolved_status_id"]}
        af.op_write(api, "PATCH", "/api/v3/work_packages/%s" % wp["id"], {"lockVersion": lock_version, "_links": links})
        verdict += (" → Resolved, đã chuyển " if review else " → đã chuyển ") + dcfg["qa_user_name"]
        fail_count(display_id, 0)
    elif verdict in ("KHÔNG ĐẠT", "KHÔNG TỰ TEST ĐƯỢC") and fix_missing:
        verdict += " — không tính: %s (QA theo yêu cầu); không giao kiểm chứng, không đổi ticket" % fix_missing
        qa_issues.record("qa_fix_not_deployed", "QA theo yêu cầu khi %s → %s (không tính)" % (fix_missing, verdict),
                         ticket=display_id, path=os.path.dirname(path), build=deployed)
    elif verdict == "KHÔNG ĐẠT":
        verdict += handle_fail(api, acfg, dcfg, wp, display_id, path, text, commits)
    elif verdict == "KHÔNG TỰ TEST ĐƯỢC":
        result = af.report_section(text, "Kết quả")
        if re.match(r"(Gemini lỗi|Gemini không trả kết quả|Gemini chưa đăng nhập)", result):
            # Lỗi của công cụ QA, không phải ticket: không giao Claude, không ghi qa-history → lượt sau QA lại.
            verdict += " " + QA_TOOL_ERROR
            kind = ("gemini_no_login" if result.startswith("Gemini chưa đăng nhập") else
                    "gemini_timeout" if "không trả lời sau" in result else
                    "gemini_empty" if result.startswith("Gemini không trả kết quả") else "gemini_error")
            qa_issues.record(kind, result, ticket=display_id, path=qa_dir, build=deployed)
        else:
            # Claude kiểm chứng: QA có thể tự test được không (QA SAI → rule cho lần sau), hay cần tester test tay.
            verdict += handle_fail(api, acfg, dcfg, wp, display_id, path, text, commits)
    elif verdict == "KHÔNG RÕ YÊU CẦU":
        # Không test: comment điểm chưa rõ + câu hỏi, chuyển UNREVIEWED (vẫn giao cho mình) để người quyết định.
        body = af.report_section(text, "Kết quả") or "QA tự động không xác định được cần kiểm tra gì."
        comment = "**[QA tự động] Chưa test trên môi trường test (%s): yêu cầu chưa rõ** — chuyển UNREVIEWED.\n\n%s" % (
            deployed, af.for_tester(body)[:3000])
        comment += "\n".join(af.evidence_lines(api, wp["id"], text, qa_dir))
        af.op_write(api, "POST", "/api/v3/work_packages/%s/activities" % wp["id"], {"comment": {"raw": comment}})
        lock_version = api.get("/api/v3/work_packages/%s" % wp["id"])["lockVersion"]
        af.op_write(api, "PATCH", "/api/v3/work_packages/%s" % wp["id"], {
            "lockVersion": lock_version,
            "_links": {"status": {"href": "/api/v3/statuses/%s" % acfg["review_status_id"]}}})
        verdict += " → đã chuyển UNREVIEWED"
    report_dir = os.path.expanduser(acfg.get("report_dir") or "")
    if report_dir:
        os.makedirs(report_dir, exist_ok=True)
        shutil.copy(path, os.path.join(report_dir, os.path.basename(qa_dir) + ".md")) if text else None
    inbox(cfg, "**QA SERVER** %s — %s · %s" % (display_id, verdict, path))
    notify("[QA SERVER] %s: %s" % (display_id, verdict), wp.get("subject", ""))
    return verdict, path


QA_HISTORY = os.path.join(envconf.autofix_root(), "qa-history.json")


def resolved_mine(api, cfg, acfg, dcfg=None):
    """Ticket đang Resolved (hoặc trạng thái qa_review_status_ids, vd Review) và giao cho mình: ứng viên QA dù không còn
    trong hàng chờ / đợt deploy mới."""
    ids = [str(acfg["resolved_status_id"])] + [str(x) for x in ((dcfg or {}).get("qa_review_status_ids") or [])]
    wps = api.my_work_packages(cfg["project"], ids)
    return sorted(w.get("displayId") or "WP-%s" % w["id"] for w in wps)


def be_contains(acfg, be_image, hashes):
    """Image BE đang chạy (build từ commit ghi trong be-images.json) đã chứa các commit sửa chưa. None = không rõ."""
    try:
        with open(os.path.join(os.path.expanduser(acfg["root"]), "be-images.json"), encoding="utf-8") as f:
            src = json.load(f).get(be_image or "")
    except (OSError, ValueError):
        src = None
    if not src:
        return None
    return all(subprocess.run(["git", "merge-base", "--is-ancestor", h, src], cwd=acfg["be_repo"]).returncode == 0
               for h in hashes)


def qa_history(display_id=None, build=None, verdict=None):
    """Kết quả QA gần nhất theo bản build (fe|be). Có build + verdict thì ghi; không thì trả bản ghi của ticket."""
    try:
        with open(QA_HISTORY, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if display_id and verdict is not None:
        data[display_id] = {"build": build, "verdict": verdict, "at": datetime.now().isoformat(timespec="seconds")}
        with open(QA_HISTORY + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(QA_HISTORY + ".tmp", QA_HISTORY)
    return data.get(display_id) if display_id else data


def review_queue(api=None):
    """Hàng QA của mọi dự án bật QA (gộp)."""
    out = {"items": [], "build": "", "server_up": False, "at": time.time()}
    for proj, _ in deploy_targets():
        if not proj["qa"]:
            continue
        r = _review_queue(api, proj)
        for it in r["items"]:
            it["project"] = proj["key"]
        out["items"] += r["items"]
        out["build"] = out["build"] or r["build"]
        out["server_up"] = out["server_up"] or r["server_up"]
    return out


def _review_queue(api=None, proj=None):
    """
    Ticket giao cho mình ở trạng thái qa_review_status_ids (vd Review) + hàng chờ QA: tình trạng từng ticket cho trang
    theo dõi. Mỗi mục: display_id, wp_id, subject, status, state (waiting | no_commit | not_deployed | done), note,
    last (kết quả QA gần nhất), build (bản đang chạy).
    """
    cfg, acfg, dcfg = load(proj)
    api = api or op_watch.OpenProject(cfg["url"], cfg["api_key"])
    review_ids = [str(x) for x in dcfg.get("qa_review_status_ids") or []]
    wps = api.my_work_packages(cfg["project"], review_ids) if review_ids else []
    queued = set(load_pending())
    fp = fingerprint(dcfg)
    build = "%s|%s" % (fp.get("fe"), fp.get("be")) + custom_build_key(acfg)
    try:
        lag = fe_drift(acfg, dcfg, fp)
    except Exception:  # noqa: BLE001 — chỉ để hiện lý do trên trang theo dõi
        lag = None
    out = []
    for w in wps:
        t = w.get("displayId") or "WP-%s" % w["id"]
        last = qa_history(t) or {}
        fe_h = [l.split()[0] for l in git_lines(acfg["fe_repo"], "log", "--no-merges", "-E", "--grep=" + envconf.ticket_tag_rx(t),
                                                 "--format=%H", "origin/" + acfg["fe_upstream"])]
        be_h = [l.split()[0] for l in git_lines(acfg["be_repo"], "log", "--no-merges", "-E", "--grep=" + envconf.ticket_tag_rx(t),
                                                 "--format=%H", "origin/" + acfg["be_upstream"])]
        if last.get("build") == build:
            state, note = "done", "đã QA trên bản này: %s" % last.get("verdict")
        elif not fe_h and not be_h:
            state, note = "no_commit", "chưa có commit [%s] trên %s / %s" % (t, acfg["fe_upstream"], acfg["be_upstream"])
        elif (fe_h and fe_contains(acfg, fp.get("fe"), fe_h) is not True) or \
                (be_h and be_contains(acfg, fp.get("be"), be_h) is not True):
            state, note = "not_deployed", "bản đang chạy chưa có bản sửa — chờ đợt merge + deploy"
            if lag and fe_h and fe_contains(acfg, lag["latest"], fe_h) is True:
                note = drift_text(lag)  # bản sửa đã nằm trong bản FE mới nhất, chỉ là server chưa chạy bản đó
        else:
            state, note = "waiting", "chờ lượt kiểm tra kế tiếp (tối đa 10 phút)"
        out.append({"display_id": t, "wp_id": w["id"], "subject": w.get("subject", ""),
                    "status": (w["_links"].get("status") or {}).get("title"), "state": state, "note": note,
                    "fe_commits": len(fe_h), "be_commits": len(be_h), "last": last, "queued": t in queued})
    seen = {x["display_id"] for x in out}
    gone = []
    for t in sorted(queued - seen):
        # Ticket hàng chờ đã chuyển người khác (vd QA đạt → giao tester): không còn chờ QA của mình — bỏ khỏi hàng chờ
        # thay vì hiện "Chờ QA trên server" mãi.
        if not af.ticket_still_mine(api, t):
            gone.append(t)
            continue
        last = qa_history(t) or {}
        done = last.get("build") == build
        out.append({"display_id": t, "wp_id": None, "subject": "", "status": "hàng chờ QA",
                    "state": "done" if done else "waiting",
                    "note": ("đã QA trên bản này: %s" % last.get("verdict")) if done
                    else "trong hàng chờ QA (đợt deploy trước chưa test xong)", "last": last, "queued": True})
    if gone:
        with _PendingLock():
            cur, added = _pending_read()
            _pending_write([x for x in cur if x not in gone], "bỏ ticket đã chuyển người khác: " + ", ".join(gone),
                           {k: v for k, v in added.items() if k not in gone})
    return {"items": out, "build": build, "server_up": bool(fp.get("fe")), "at": time.time()}


def review_watch():
    for proj, _ in deploy_targets():
        if proj["qa"]:
            try:
                _review_watch(proj)
            except Exception as ex:  # noqa: BLE001 — dự án này lỗi không chặn dự án khác
                log("review-watch %s lỗi: %s" % (proj["name"], ex))


def _review_watch(proj):
    """
    op-watch gọi định kỳ (on_tick): ticket giao cho mình vừa chuyển sang trạng thái qa_review_status_ids (vd Review) mà
    chưa QA trên bản đang chạy → QA ngay (không deploy). Đang có merge / QA khác, hoặc server không trả lời → bỏ qua lượt
    này, không báo lỗi (lượt sau / đợt merge theo lịch sẽ làm).
    """
    cfg, acfg, dcfg = load(proj)
    if not dcfg.get("qa_review_status_ids") or not qa_enabled(acfg, dcfg):
        return
    root = os.path.expanduser(acfg["root"])
    os.makedirs(root, exist_ok=True)
    lk = open(os.path.join(root, ".review-watch.lock"), "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    if runstate.qa_busy(root) or runstate.merge_running():
        return
    api = op_watch.OpenProject(cfg["url"], cfg["api_key"])
    review_wps = api.my_work_packages(cfg["project"], [str(x) for x in dcfg["qa_review_status_ids"]])
    ids = [w.get("displayId") for w in review_wps]
    queued = load_pending()  # hàng chờ QA (vd lỗi công cụ QA lượt trước) — QA lại, không đợi đợt deploy sau
    ids = sorted(set(ids) | set(queued))
    if not ids or not wait_up(dcfg, None, minutes=0.3, revive=False):
        return
    fp = fingerprint(dcfg)
    if not fp.get("fe"):
        return
    try:
        lag = fe_drift(acfg, dcfg, fp, fetch=True)
    except Exception as ex:  # noqa: BLE001 — chỉ để ghi lý do, lỗi không chặn QA
        log("review-watch: không so được bản FE với %s: %s" % (acfg["fe_upstream"], ex))
        lag = None
    if lag:
        # review-watch không deploy: chỉ ghi rõ lý do ticket còn chờ; đợt merge / deploy kế tiếp sẽ deploy lại FE.
        log("review-watch: %s (đợt merge + deploy kế tiếp sẽ làm)" % drift_text(lag))
    build = "%s|%s" % (fp.get("fe"), fp.get("be"))
    root_status = os.path.join(root, ".status")
    review = set()
    for w in review_wps:
        did = w.get("displayId")
        if not did or _autofix_busy(root_status, did):
            continue  # autofix đang sửa ticket này (vd sau QA không đạt) — QA khi xong
        last = qa_history(did) or {}
        if last.get("build") != build:
            review.add(did)  # chưa QA trên bản này
        elif entered_status_after(api, w, last.get("at")):
            review.add(did)  # chuyển sang Review SAU lần QA trước (vd mình thêm hướng dẫn rồi mở lại)
    cands = sorted(review | {t for t in queued if (qa_history(t) or {}).get("build") != build
                             and tool_errors(t, build) < QA_TOOL_RETRY_MAX})
    if cands:
        log("ticket Review / hàng chờ cần QA trên bản đang chạy: %s" % ", ".join(cands))
        run_one(proj, only=cands, auto_only=True, review=review)


def _autofix_busy(status_dir, display_id):
    try:
        with open(os.path.join(status_dir, display_id + ".json"), encoding="utf-8") as f:
            st = json.load(f)
        return st.get("state") in af.ACTIVE_STATES and af.status_alive(st)  # trạng thái cũ của tiến trình đã chết thì bỏ qua
    except (OSError, ValueError):
        return False


def entered_status_after(api, wp, at_local):
    """Ticket chuyển sang trạng thái hiện tại SAU thời điểm at_local (ISO giờ máy, lúc QA lần trước)?"""
    if not at_local:
        return True
    try:
        since = datetime.fromisoformat(at_local).astimezone()
    except ValueError:
        return False
    title = ((wp.get("_links") or {}).get("status") or {}).get("title") or ""
    for act in reversed(api.activities(wp["id"])):
        for d in act.get("details") or []:
            if re.search(r"Status changed from .+ to %s\s*$" % re.escape(title), d.get("raw") or ""):
                when = datetime.fromisoformat(act["createdAt"].replace("Z", "+00:00"))
                return when > since
    return False


def deploy_only(cfg, acfg, dcfg, dry_run=False, qa_requested=False):
    """Dự án không QA tự động: chỉ deploy các repo có commit mới (deploy "command" / fe-bundle / be-image)."""
    if qa_requested:
        log("dự án %s chưa bật QA tự động (tab Dự án) — bỏ qua QA" % P.current(acfg)["name"])
        return
    root = os.path.expanduser(acfg["root"])
    os.makedirs(root, exist_ok=True)
    commits = pending(acfg, dcfg)
    drift = None if commits.get("FE") else fe_drift(acfg, dcfg)
    bdrift = None if commits.get("BE") else be_drift(acfg, dcfg)
    log("chưa deploy: %s" % (", ".join("%s %d commit" % (k, len(v)) for k, v in commits.items()) or "không có repo deploy"))
    if drift:
        log(drift_text(drift))
    if bdrift:
        log(be_drift_text(bdrift))
    if dry_run or not (any(commits.values()) or drift or bdrift):
        return
    logf = open(os.path.join(root, "deploy-%s-%s.log" % (P.current(acfg)["key"], datetime.now().strftime("%m%d-%H%M"))),
                "w", encoding="utf-8")
    dlock = deploy_lock(dcfg)  # noqa: F841 — giữ khoá tới hết hàm (đóng khi ra khỏi hàm)
    parts, _, errors = deploy_parts(acfg, dcfg, root, logf, commits, drift, bdrift)
    if errors:
        msg = _deploy_error_msg(errors, parts, logf)
        log(msg)
        inbox(cfg, "**DEPLOY 86 LỖI** " + msg)
        notify("[DEPLOY 86 LỖI]", msg)
        return
    msg = "đã deploy %s (dự án không QA tự động)" % ", ".join(parts)
    log(msg)
    inbox(cfg, "**DEPLOY 86** " + msg)
    notify("[DEPLOY 86]", msg)


def run_all(dry_run=False, only=None, auto_only=False, force=False, review=None, project=None):
    """Deploy + QA lần lượt từng dự án (merge_to_dev gọi sau merge; --qa chỉ các dự án của ticket được chọn)."""
    for proj, tickets in deploy_targets(only, project):
        try:
            run_one(proj, dry_run, tickets if only else None, auto_only, force, review)
        except Exception as ex:  # noqa: BLE001 — dự án này lỗi vẫn deploy dự án khác
            log("dự án %s: deploy / QA lỗi: %s" % (proj["name"], ex))
            inbox(load(proj)[0], "**DEPLOY 86 LỖI** %s" % str(ex).splitlines()[0][:300])
            qa_issues.record("merge_conflict" if "xung đột" in str(ex) else "other",
                             "dự án %s: deploy / QA lỗi: %s" % (proj["name"], (str(ex).splitlines() or [repr(ex)])[0][:300]),
                             phase="server", traceback=traceback.format_exc())
    if not dry_run:
        qa_issues.write_report()  # ~/Downloads/autofix-reports/qa-issues.md (14 ngày)


def run_one(proj, dry_run=False, only=None, auto_only=False, force=False, review=None):
    cfg, acfg, dcfg = load(proj)
    if len(load_all()[1]) > 1:
        log("— dự án %s (OP %s)" % (proj["name"], proj["op_project"]))
    if not qa_enabled(acfg, dcfg):
        return deploy_only(cfg, acfg, dcfg, dry_run, bool(only))
    root = os.path.expanduser(acfg["root"])
    os.makedirs(root, exist_ok=True)
    api = op_watch.OpenProject(cfg["url"], cfg["api_key"])
    me_id = api.me()["id"]
    deployed_parts, commits = [], pending(acfg, dcfg)
    waiting = load_pending()
    drift = bdrift = None
    auto = set()  # ticket lấy từ OpenProject (Resolved, giao cho mình) — chỉ QA khi bản đang chạy đã có bản sửa
    if only:
        tickets = list(only)
        if auto_only:  # review_watch: cùng điều kiện như ticket lấy từ OpenProject (có bản sửa trên server, chưa QA)
            auto = set(only)
    else:
        new = sorted({t for items in commits.values() for _, s in items for t in re.findall(envconf.TICKET_TAG_RX, s)})
        try:
            auto = set(resolved_mine(api, cfg, acfg, dcfg)) - set(new) - set(waiting)
        except Exception as ex:  # noqa: BLE001 — không đọc được OpenProject thì vẫn QA như cũ
            log("không lấy được danh sách Resolved: %s" % ex)
        tickets = sorted(set(new) | set(waiting) | auto)
        log("chưa deploy: %s · ticket mới: %s · hàng chờ QA: %s · Resolved/Review chưa QA: %s" % (
            ", ".join("%s %d commit" % (k, len(v)) for k, v in commits.items()), ", ".join(new) or "không có", ", ".join(waiting) or "trống",
            ", ".join(sorted(auto)) or "không có"))
        # FE 0 commit mới nhưng server chưa chạy "update version" mới nhất (vd đợt trước BE build lỗi nên FE đã build
        # mà chưa rollout) → deploy lại FE, không thì ticket chờ bản sửa trong bản đó đợi mãi.
        drift = None if commits.get("FE") else fe_drift(acfg, dcfg)
        if drift:
            log(drift_text(drift) + (" (dry-run: không đổi gì)" if dry_run else ""))
            if not dry_run:
                qa_issues.record("fe_drift", drift_text(drift), build=drift.get("running"), latest=drift.get("latest"))
        bdrift = None if commits.get("BE") else be_drift(acfg, dcfg)
        if bdrift:
            log(be_drift_text(bdrift) + (" (dry-run: không đổi gì)" if dry_run else ""))
            if not dry_run:
                qa_issues.record("be_drift", be_drift_text(bdrift), build=bdrift.get("running"), latest=bdrift.get("image"))
        if dry_run or not (tickets or drift or bdrift):
            return
    fe_version, dlock = None, None
    if not only and (any(commits.values()) or drift or bdrift):
        logf = open(os.path.join(root, "deploy-%s.log" % datetime.now().strftime("%m%d-%H%M")), "w", encoding="utf-8")
        what = ["%s %d commit" % (k, len(v)) for k, v in commits.items() if v]
        if drift:
            what.append("FE deploy lại bản %s (server đang %s)" % (drift["latest"], drift["running"]))
        if bdrift:
            what.append("BE rollout lại %s (server đang %s)" % (bdrift["image"], bdrift["running"]))
        dlock = deploy_lock(dcfg)
        notify("[DEPLOY 86]", "Bắt đầu deploy: " + ", ".join(what))
        parts, fe_version, errors = deploy_parts(acfg, dcfg, root, logf, commits, drift, bdrift)
        deployed_parts.extend(parts)
        if errors:
            msg = _deploy_error_msg(errors, parts, logf)
            log(msg)
            save_pending(tickets, "deploy lỗi")
            inbox(cfg, "**DEPLOY 86 LỖI** " + msg)
            notify("[DEPLOY 86 LỖI]", msg)
            return
        if not wait_up(dcfg, fe_version):
            msg = "server chưa lên sau %d phút (%s) — chưa QA" % (dcfg["wait_minutes"], ", ".join(deployed_parts))
            qa_issues.record("server_not_up", msg, build=", ".join(deployed_parts), path=logf.name, tickets=tickets)
            save_pending(tickets, "server chưa lên sau deploy")
            inbox(cfg, "**DEPLOY 86 LỖI** " + msg)
            notify("[DEPLOY 86 LỖI]", msg)
            return
        msg = "đã deploy %s · QA %d ticket" % (", ".join(deployed_parts), len(tickets))
        log(msg)
        inbox(cfg, "**DEPLOY 86** " + msg)
        notify("[DEPLOY 86]", msg)
        if not tickets:
            return

    if not deployed_parts and not wait_up(dcfg, None, minutes=dcfg.get("alive_wait_minutes", 5)):
        msg = "server không trả lời (FE %s / API %s) — chưa QA, giữ hàng chờ" % (dcfg["fe_url"], dcfg["api_url"])
        log(msg)
        qa_issues.record("server_down", msg, tickets=tickets)
        save_pending(tickets, "server không sống")
        inbox(cfg, "**DEPLOY 86 LỖI** " + msg)
        notify("[DEPLOY 86 LỖI]", msg)
        return
    baseline = fingerprint(dcfg)
    if not baseline.get("fe"):
        msg = "không đọc được version FE trên %s — chưa QA, giữ hàng chờ" % dcfg["fe_url"]
        log(msg)
        qa_issues.record("fe_version_unreadable", msg, tickets=tickets)
        save_pending(tickets, "không đọc được version FE")
        inbox(cfg, "**DEPLOY 86 LỖI** " + msg)
        return
    deployed = ", ".join(deployed_parts) or "bản đang chạy: FE %s, BE %s" % (baseline["fe"], baseline["be"])
    log("dấu server: %s" % baseline)
    lag = fe_drift(acfg, dcfg, baseline)  # còn lệch (vd --qa / review-watch không deploy) → ghi rõ lý do chờ
    if lag:
        log(drift_text(lag))

    def guard():
        return describe_change(baseline, fingerprint(dcfg))

    lock = open(os.path.join(root, ".run.lock"), "w")
    remaining, done = list(tickets), {}
    qlock = qa_lock(dcfg, dlock)  # deploy của lượt này xong → hạ xuống khoá đọc; không deploy → chờ deploy khác xong
    open(QA_ACTIVE, "w").close()
    try:
        _qa_loop(api, cfg, acfg, dcfg, me_id, tickets, commits, deployed_parts, deployed, baseline, guard, lock,
                 waiting, remaining, done, auto=auto, force=set(only or []) if force else set(), review=set(review or []),
                 fe_lag=lag)
    finally:
        if os.path.exists(QA_ACTIVE):
            os.remove(QA_ACTIVE)
        qlock.close()


def _qa_loop(api, cfg, acfg, dcfg, me_id, tickets, commits, deployed_parts, deployed, baseline, guard, lock,
             waiting, remaining, done, auto=(), force=(), review=(), fe_lag=None):
    """QA các ticket, tối đa qa_parallel ticket cùng lúc (Gemini); server đổi giữa chừng thì dừng tất cả."""
    mu = threading.Lock()
    stop = {"msg": None}
    retry = set()  # lỗi công cụ QA → giữ hàng chờ cho lượt kiểm tra sau

    def one(display_id):
        if stop["msg"]:
            return
        started_at = _now_us()
        hashes = [(label, repo, [h for h, s in commits[label] if re.search(envconf.ticket_tag_rx(display_id), s)] or
                   [l.split()[0] for l in git_lines(repo, "log", "--no-merges", "-E", "--grep=" + envconf.ticket_tag_rx(display_id),
                                                    "--format=%H", "origin/" + up)])
                  for label, repo, up in [("FE", acfg["fe_repo"], acfg["fe_upstream"]),
                                          ("BE", acfg["be_repo"], acfg["be_upstream"])] +
                  [(r["label"], r["path"], r["deploy_ref"]) for r in acfg.get("custom_deploy") or []]]
        hashes = [x for x in hashes if x[2]]
        fe_hashes = [h for label, _, hs in hashes if label == "FE" for h in hs]
        be_hashes = [h for label, _, hs in hashes if label == "BE" for h in hs]
        build = "%s|%s" % (baseline.get("fe"), baseline.get("be")) + custom_build_key(acfg)
        cust = {r["label"]: r for r in acfg.get("custom_deploy") or []}
        cust_state = [custom_contains(acfg, cust[label], hs) for label, _, hs in hashes if label in cust]
        fix_missing = None
        if display_id in force:
            # QA tay từ trang theo dõi: bỏ điều kiện commit / bản đang chạy có bản sửa (vd ticket không cần sửa code).
            # Bản đang chạy CHẮC CHẮN chưa có bản sửa → vẫn QA nhưng kết quả không đạt không tính vào bộ đếm / không
            # giao kiểm chứng / không comment (SOAR-1164: 3 lần QA trên FE cũ → bị đẩy UNREVIEWED oan).
            missing = [label for label, ok in [("FE", fe_hashes and fe_contains(acfg, baseline["fe"], fe_hashes)),
                                               ("BE", be_hashes and be_contains(acfg, baseline["be"], be_hashes))]
                       if ok is False] + [label for (label, _, hs) in hashes if label in cust
                                          and custom_contains(acfg, cust[label], hs) is False]
            if missing:
                fix_missing = "bản %s đang chạy (FE %s, BE %s) chưa có bản sửa" % (
                    "/".join(missing), baseline.get("fe"), baseline.get("be"))
                log("%s: QA theo yêu cầu nhưng %s — kết quả không đạt sẽ không tính" % (display_id, fix_missing))
            log("%s: QA theo yêu cầu (bỏ qua điều kiện commit: FE %d, BE %d commit)"
                % (display_id, len(fe_hashes), len(be_hashes)))
        elif display_id in review:
            # Ticket vừa được chuyển sang Review (sau lần QA trước, có thể kèm hướng dẫn mới): QA lại kể cả cùng bản
            # build. Không có commit sửa → QA hành vi hiện tại (như bấm QA trên server); có commit mà bản đang chạy
            # chưa có → đợi deploy.
            if (fe_hashes and fe_contains(acfg, baseline["fe"], fe_hashes) is False) or \
                    (be_hashes and be_contains(acfg, baseline["be"], be_hashes) is False) or False in cust_state:
                log("%s: vào Review nhưng bản đang chạy chưa có bản sửa — đợi deploy%s"
                    % (display_id, " (%s)" % drift_text(fe_lag) if fe_lag else ""))
                with mu:
                    remaining.remove(display_id)
                return
            log("%s: vừa chuyển Review — QA lại (FE %d, BE %d commit)" % (display_id, len(fe_hashes), len(be_hashes)))
        elif display_id in auto:
            # Ticket Resolved lấy từ OpenProject: chỉ QA khi chắc bản đang chạy có bản sửa, và chưa QA trên bản này.
            def drop(why):
                log("%s: %s — chưa QA" % (display_id, why))
                with mu:
                    remaining.remove(display_id)
            if not hashes:
                return drop("không thấy commit [%s] trên %s / %s" % (display_id, acfg["fe_upstream"], acfg["be_upstream"]))
            if (fe_hashes and fe_contains(acfg, baseline["fe"], fe_hashes) is not True) or \
                    (be_hashes and be_contains(acfg, baseline["be"], be_hashes) is not True) or \
                    any(x is not True for x in cust_state):
                return drop("bản đang chạy (FE %s, BE %s) chưa chắc có bản sửa%s" % (
                    baseline["fe"], baseline["be"], " (%s)" % drift_text(fe_lag) if fe_lag else ""))
            last = qa_history(display_id)
            if last and last.get("build") == build:
                return drop("đã QA trên bản này (%s)" % last.get("verdict"))
        elif not hashes:
            # Ticket trong hàng chờ nhưng commit sửa chưa vào dev-ss / develop-ss (vd. còn trên nhánh cá nhân):
            # server chắc chắn chưa có bản sửa → không QA, để lại hàng chờ tới đợt merge + deploy sau.
            log("%s: chưa thấy commit [%s] trên %s / %s — để lại hàng chờ"
                % (display_id, display_id, acfg["fe_upstream"], acfg["be_upstream"]))
            return
        elif fe_hashes and fe_contains(acfg, baseline["fe"], fe_hashes) is False:
            log("%s: bản FE %s trên server chưa có bản sửa — để lại hàng chờ%s"
                % (display_id, baseline["fe"], " (%s)" % drift_text(fe_lag) if fe_lag else ""))
            return
        elif be_hashes and be_contains(acfg, baseline["be"], be_hashes) is False:
            log("%s: bản BE %s trên server chưa có bản sửa — để lại hàng chờ" % (display_id, baseline["be"]))
            return
        elif False in cust_state:
            log("%s: repo deploy tuỳ chỉnh chưa deploy bản sửa — để lại hàng chờ" % display_id)
            return
        slot = af.acquire_slot(os.path.expanduser(acfg["root"]), acfg) if dcfg["qa_engine"] != "gemini" else None
        try:
            account, account_lock = acquire_qa_account(dcfg)
            try:
                if account:
                    log("%s: QA bằng tài khoản %s" % (display_id, account))
                verdict, path = qa_ticket(api, cfg, dict(acfg, _qa_account=account) if account else acfg, dcfg, me_id,
                                          display_id, hashes, deployed, guard, fix_missing=fix_missing)
            finally:
                if account_lock:
                    account_lock.close()
            if verdict:  # "" = bỏ qua, lý do đã ghi log trong qa_ticket
                log("%s: %s" % (display_id, verdict))
            if verdict and QA_TOOL_ERROR not in verdict:
                qa_history(display_id, build, verdict)
            elif verdict:
                # Lỗi công cụ QA: giữ trong hàng chờ để lượt kiểm tra 10 phút (review_watch) QA lại, tối đa
                # QA_TOOL_RETRY_MAX lần trên bản build này (trước đây ticket rời hàng chờ, phải đợi đợt deploy sau).
                n = tool_errors(display_id, build, add=True)
                if n < QA_TOOL_RETRY_MAX:
                    with mu:
                        retry.add(display_id)
                    log("%s: lỗi công cụ QA lần %d/%d — giữ hàng chờ, QA lại lượt kiểm tra sau"
                        % (display_id, n, QA_TOOL_RETRY_MAX))
                else:
                    inbox(cfg, "**QA SERVER LỖI CÔNG CỤ** %s — %d lần trên bản %s, ngừng thử (QA lại ở đợt deploy sau"
                                  " hoặc bấm QA trên server)" % (display_id, n, build))
                    qa_issues.record("qa_tool_retry_exhausted", "lỗi công cụ QA %d lần trên bản %s, ngừng thử" % (n, build),
                                     ticket=display_id, build=build, path=path)
        except ServerChanged as ex:
            with mu:
                if not stop["msg"]:
                    stop["msg"] = "%s (%s)" % (display_id, ex)
            return
        except Exception as ex:  # noqa: BLE001
            log("%s: QA lỗi %s" % (display_id, ex))
            qa_issues.record("qa_exception", "QA lỗi: %s" % ex, ticket=display_id, build=build,
                             traceback=traceback.format_exc())
            inbox(cfg, "**QA SERVER LỖI** %s — %s" % (display_id, str(ex).splitlines()[0][:300]))
        finally:
            if slot:
                fcntl.flock(slot, fcntl.LOCK_UN)
        with mu:
            remaining.remove(display_id)
            done[display_id] = started_at
            save_merged_pending(waiting, done, remaining, retry, "đang QA")

    # Số ticket QA cùng lúc đọc lại từ cấu hình mỗi vài giây: đổi trên trang theo dõi thì áp dụng ngay cho các ticket
    # còn đang xếp hàng trong lượt này (ticket đang test vẫn chạy tiếp).
    gate = threading.Condition()
    active = {"n": 0}

    def limit():
        try:
            return max(1, int(envconf.deploy_config().get("qa_parallel") or dcfg.get("qa_parallel") or 1))
        except (ValueError, TypeError):
            return max(1, int(dcfg.get("qa_parallel") or 1))

    def gated(display_id):
        with gate:
            while active["n"] >= limit() and not stop["msg"]:
                gate.wait(3)
            active["n"] += 1
        try:
            one(display_id)
        finally:
            with gate:
                active["n"] -= 1
                gate.notify_all()

    with ThreadPoolExecutor(max_workers=min(10, max(1, len(tickets)))) as pool:
        list(pool.map(gated, list(tickets)))
    if stop["msg"]:
        msg = "server 86 thay đổi trong lúc QA %s — tạm dừng, %d ticket vào hàng chờ: %s" % (
            stop["msg"], len(remaining), ", ".join(remaining))
        log(msg)
        qa_issues.record("server_changed", msg, build="%s|%s" % (baseline.get("fe"), baseline.get("be")),
                         tickets=list(remaining))
        save_merged_pending(waiting, done, remaining, retry, stop["msg"])
        inbox(cfg, "**QA SERVER TẠM DỪNG** " + msg)
        notify("[QA SERVER] tạm dừng", "Server 86 vừa bị cập nhật / restart — QA tiếp ở lần chạy sau")
        return
    save_merged_pending(waiting, done, remaining, retry, "lỗi công cụ QA — thử lại" if retry else "")

def print_rollout_plan(parts, strategy=None, destructive=False):
    """--rollout-plan: in lệnh sẽ chạy (dry-run, không ssh). Mật khẩu không in."""
    dcfg = dict(DEFAULTS)
    dcfg.update(envconf.overlay(envconf.deploy_config(), ROLLOUT_ENV))
    dcfg.setdefault("base", "~/soar_v2.0")
    changes = []
    if "fe" in parts:
        changes.append({"part": "fe", "service": dcfg["fe_service"], "container": dcfg["fe_container"],
                        "old_image": "%s:<bản-cũ>" % dcfg["fe_image"], "new_image": "%s:<VERSION>" % dcfg["fe_image"],
                        "version": "<VERSION>"})
    if "be" in parts:
        changes.append({"part": "be", "service": dcfg["be_service"], "container": dcfg["be_container"],
                        "old_image": "%s:<bản-cũ>" % dcfg["be_image"], "new_image": "%s:<TAG>" % dcfg["be_image"],
                        "version": "<TAG>", "destructive": ["<dropColumn ...> (giả định)"] if destructive else []})
    strategy = strategy or dcfg.get("deploy_strategy") or "bluegreen"
    print("# strategy=%s, server %s:%s (dry-run: preflight / kiểm tra sống coi như đạt)"
          % (strategy, dcfg.get("host", "?"), dcfg["base"]))
    for ch, how in plan_parts(dcfg, changes, strategy):
        print("# %s → %s" % (ch["part"].upper(), how))
    rollout(dcfg, changes, dry=True, strategy=strategy)


def main():
    parser = argparse.ArgumentParser(description="Deploy lên server test 86 rồi QA tự động từng ticket.")
    parser.add_argument("--dry-run", action="store_true", help="chỉ liệt kê commit / ticket chưa deploy")
    parser.add_argument("--qa", nargs="+", metavar="TICKET", help="chỉ QA các ticket này trên bản đang chạy")
    parser.add_argument("--force", action="store_true",
                        help="cùng --qa: QA kể cả khi chưa có commit / bản đang chạy chưa có bản sửa")
    parser.add_argument("--review-watch", action="store_true",
                        help="QA ngay ticket của mình ở trạng thái qa_review_status_ids chưa QA trên bản đang chạy "
                             "(op-watch gọi định kỳ)")
    parser.add_argument("--resume", action="store_true",
                        help="QA tiếp hàng chờ (ticket dở do server bị cập nhật); có commit mới thì deploy trước")
    parser.add_argument("--rollout-plan", nargs="*", choices=["fe", "be"], metavar="fe|be",
                        help="chỉ IN các lệnh rollout (bluegreen / service / recreate) sẽ chạy trên server cho FE/BE "
                             "(mặc định cả hai) với image giả định — không ssh, không build, không đổi gì")
    parser.add_argument("--strategy", choices=STRATEGIES, help="cùng --rollout-plan: thử cách khác DEPLOY_STRATEGY")
    parser.add_argument("--project", help="chỉ deploy / QA dự án này (mã hoặc tiền tố, xem tab Dự án)")
    parser.add_argument("--destructive", action="store_true",
                        help="cùng --rollout-plan: giả định BE có migration phá cấu trúc")
    args = parser.parse_args()
    if args.rollout_plan is not None:
        print_rollout_plan(args.rollout_plan or ["fe", "be"], args.strategy, args.destructive)
        return
    if args.review_watch:
        review_watch()
        return
    run_all(dry_run=args.dry_run, only=args.qa, force=bool(args.force and args.qa), project=args.project)


if __name__ == "__main__":
    main()
