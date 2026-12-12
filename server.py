from flask import Flask, request, jsonify
from flask_cors import CORS
import threading
import time
import win32print
import win32ui

app = Flask(__name__)

# ---------------------------------------------------------------------------
# 출력 스택 방지
# 프린터가 꺼져 있거나 연결이 끊긴 상태에서 보낸 출력이 윈도우 대기열에 남아 있으면,
# 나중에 프린터가 연결되는 순간 밀린 출력이 한꺼번에 나온다.
# 그래서 출력을 보낸 뒤 JOB_TIMEOUT 안에 대기열에서 빠지지 않으면 그 작업을 지우고 실패로 응답한다.
# 출력 전에 대기열에 남아 있는 작업도 모두 지운다. 재시도는 하지 않는다.
# ---------------------------------------------------------------------------
JOB_TIMEOUT = 10  # 초
POLL_INTERVAL = 0.2

print_lock = threading.Lock()

# 프린터가 출력할 수 없는 상태
PRINTER_BAD_STATUS = (
    win32print.PRINTER_STATUS_ERROR
    | win32print.PRINTER_STATUS_PAPER_JAM
    | win32print.PRINTER_STATUS_PAPER_OUT
    | win32print.PRINTER_STATUS_OFFLINE
    | win32print.PRINTER_STATUS_NOT_AVAILABLE
    | win32print.PRINTER_STATUS_DOOR_OPEN
    | win32print.PRINTER_STATUS_USER_INTERVENTION
)
PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x400

# 작업이 막혀 있는 상태
JOB_BAD_STATUS = (
    win32print.JOB_STATUS_ERROR
    | win32print.JOB_STATUS_OFFLINE
    | win32print.JOB_STATUS_PAPEROUT
    | win32print.JOB_STATUS_BLOCKED_DEVQ
    | win32print.JOB_STATUS_USER_INTERVENTION
)


class PrintError(Exception):
    pass


def _delete_job(handle, job_id):
    try:
        win32print.SetJob(handle, job_id, 0, None, win32print.JOB_CONTROL_DELETE)
        print(f"Deleted print job {job_id}")
    except Exception as e:
        print(f"Failed to delete job {job_id}: {e}")


def _clear_queue(handle):
    for job in win32print.EnumJobs(handle, 0, -1, 1):
        print(f"Clearing stale job {job['JobId']} ({job.get('pDocument')})")
        _delete_job(handle, job["JobId"])


def _check_printer_ready(handle):
    info = win32print.GetPrinter(handle, 2)
    if info["Attributes"] & PRINTER_ATTRIBUTE_WORK_OFFLINE:
        raise PrintError("프린터가 오프라인 상태입니다")
    if info["Status"] & PRINTER_BAD_STATUS:
        raise PrintError(f"프린터 상태 오류 (status={hex(info['Status'])})")


def _wait_for_job(handle, doc_name):
    """작업이 대기열에서 빠지면(=프린터로 전달 완료) 반환. 아니면 지우고 PrintError."""
    deadline = time.monotonic() + JOB_TIMEOUT
    job_id = None
    while time.monotonic() < deadline:
        job = next(
            (j for j in win32print.EnumJobs(handle, 0, -1, 1) if j.get("pDocument") == doc_name),
            None,
        )
        if job is None:
            return
        job_id = job["JobId"]
        if job["Status"] & JOB_BAD_STATUS:
            _delete_job(handle, job_id)
            raise PrintError("프린터 연결을 확인해 주세요 (출력 작업 오류)")
        time.sleep(POLL_INTERVAL)

    if job_id is not None:
        _delete_job(handle, job_id)
    raise PrintError("프린터 연결을 확인해 주세요 (출력 시간 초과)")


def print_order_safely(order_number: str):
    with print_lock:  # 동시에 들어온 요청이 서로의 작업을 지우지 않도록 하나씩 처리
        printer_name = win32print.GetDefaultPrinter()
        handle = win32print.OpenPrinter(printer_name)
        try:
            _clear_queue(handle)
            _check_printer_ready(handle)
            # win32ui StartDoc은 작업 번호를 돌려주지 않아서 고유한 문서 이름으로 작업을 찾는다
            doc_name = f"Order {order_number} {time.time_ns()}"
            print_order(order_number, doc_name)
            _wait_for_job(handle, doc_name)
        except Exception:
            # 실패한 작업이 대기열에 남아 나중에 출력되지 않도록 정리
            _clear_queue(handle)
            raise
        finally:
            win32print.ClosePrinter(handle)

# CORS 설정을 더 명시적으로 설정
CORS(app, resources={
    r"/*": {
        "origins": "*",
        "methods": ["GET", "POST", "OPTIONS"],
        "allow-headers": ["Content-Type", "Authorization"]
    }
})

# ---------------------------------------------------------------------------
# 영수증 레이아웃 (203dpi: 8px ≈ 1mm)
# 용지는 58mm 롤(내용 길이만큼 나옴)이라, 위 여백과 줄 간격을 줄이면 용지가 짧아진다.
# ---------------------------------------------------------------------------
NUMBER_SCALE = 2 / 3   # 주문번호 크기: 폭에 맞춘 크기의 2/3 (기존 대비 1/3 축소)
TOP_MARGIN = 30        # 맨 위 여백 px (기존 50)
LINE_GAP = 20          # 줄 사이 여백 px (기존 30)


def print_order(order_number: str, doc_name: str = "Order Print"):
    printer_name = win32print.GetDefaultPrinter()
    hDC = win32ui.CreateDC()
    hDC.CreatePrinterDC(printer_name)
    hDC.StartDoc(doc_name)
    hDC.StartPage()

    PRINT_WIDTH = 384
    font_size = 260
    
    # 주문번호 폰트 크기 계산 (기존 로직 유지)
    while True:
        font = win32ui.CreateFont({
            "name": "Arial",
            "height": font_size,
            "weight": 700,
        })
        hDC.SelectObject(font)
        text_w, text_h = hDC.GetTextExtent(order_number)
        if text_w <= PRINT_WIDTH:
            break
        font_size -= 10
        if font_size < 80:
            break
    
    # 작은 폰트 크기 설정 (폭에 맞춘 크기 기준이라 기존과 동일)
    small_font_size = max(60, font_size // 5)

    # 주문번호만 1/3 축소
    font_size = int(font_size * NUMBER_SCALE)

    x = 0
    y = TOP_MARGIN
    
    # 1. "주문번호" 텍스트 출력 (작은 폰트)
    small_font = win32ui.CreateFont({
        "name": "Arial",
        "height": small_font_size,
        "weight": 400,
    })
    hDC.SelectObject(small_font)
    _, label_h = hDC.GetTextExtent("주문번호")
    hDC.TextOut(x, y, "주문번호")
    
    # 2. 주문번호 출력 (큰 폰트)
    y += label_h + LINE_GAP
    order_font = win32ui.CreateFont({
        "name": "Arial",
        "height": font_size,
        "weight": 700,
    })
    hDC.SelectObject(order_font)
    _, order_h = hDC.GetTextExtent(order_number)
    hDC.TextOut(x, y, order_number)
    
    # 3. "달리는 푸드카페" 텍스트 출력 (작은 폰트)
    y += order_h + LINE_GAP
    hDC.SelectObject(small_font)
    hDC.TextOut(x, y, "달리는 푸드카페")
    
    hDC.EndPage()
    hDC.EndDoc()
    hDC.DeleteDC()

@app.post("/print")
def print_api():
    try:
        data = request.get_json()
        print(f"Received request: {data}")  # 디버깅용 로그
        
        if not data or "orderNumber" not in data:
            return jsonify({"error": "order is required"}), 400
        
        order_number = str(data["orderNumber"])
        print(f"Printing order: {order_number}")  # 디버깅용 로그
        
        print_order_safely(order_number)
        return jsonify({"status": "ok", "printed": order_number})
    except PrintError as e:
        print(f"Print failed: {e}")
        return jsonify({"error": str(e)}), 503
    except Exception as e:
        print(f"Error: {str(e)}")  # 디버깅용 로그
        return jsonify({"error": str(e)}), 500

@app.route("/health", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "message": "Flask server is running"})

if __name__ == "__main__":
    print("Starting Flask server on 0.0.0.0:5000")
    app.run(host="0.0.0.0", port=5000, debug=True)

