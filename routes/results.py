from flask import Blueprint, render_template, jsonify, g
from sqlalchemy import or_
from database import SessionLocal, Transfer, AuditLog
from auth import login_required
from crypto.aes import AESCipher
from crypto.blowfish import BlowfishCipher

results_bp = Blueprint("results", __name__)


@results_bp.route("/comparison", methods=["GET"])
@login_required
def comparison_page():
    uid = g.current_user.id
    db = SessionLocal()
    try:
        transfers = (
            db.query(Transfer)
            .filter(or_(Transfer.sender_id == uid, Transfer.recipient_id == uid))
            .order_by(Transfer.created_at.desc())
            .limit(20)
            .all()
        )
        return render_template("comparison.html", transfers=transfers)
    finally:
        db.close()


@results_bp.route("/admin/audit-logs", methods=["GET"])
@login_required
def audit_logs_page():
    uid = g.current_user.id
    db = SessionLocal()
    try:
        my_tids = [
            row[0]
            for row in db.query(Transfer.id)
            .filter(or_(Transfer.sender_id == uid, Transfer.recipient_id == uid))
            .all()
        ]
        query = db.query(AuditLog)
        if my_tids:
            query = query.filter(or_(AuditLog.user_id == uid, AuditLog.transfer_id.in_(my_tids)))
        else:
            query = query.filter(AuditLog.user_id == uid)
        logs = query.order_by(AuditLog.timestamp.desc()).limit(100).all()
        return render_template("audit_logs.html", logs=logs)
    finally:
        db.close()


@results_bp.route("/api/benchmark/run", methods=["GET", "POST"])
@login_required
def run_benchmark():
    """
    Runs real-time comparative benchmark of AES-128 vs Blowfish across arbitrary
    byte payload sizes (10 KB, 50 KB, 100 KB, 250 KB, 500 KB, 1000 KB).
    """
    sizes_kb = [10, 50, 100, 250, 500, 1000]
    results = []

    for size_kb in sizes_kb:
        payload = b"Z" * (size_kb * 1024)

        aes_times = []
        for _ in range(3):
            _, _, _, t_ms = AESCipher.encrypt(payload)
            aes_times.append(t_ms)
        avg_aes_ms = sum(aes_times) / len(aes_times)
        aes_throughput = size_kb / max(avg_aes_ms / 1000.0, 1e-6)

        bf_times = []
        for _ in range(3):
            _, _, _, t_ms = BlowfishCipher.encrypt(payload)
            bf_times.append(t_ms)
        avg_bf_ms = sum(bf_times) / len(bf_times)
        bf_throughput = size_kb / max(avg_bf_ms / 1000.0, 1e-6)

        results.append({
            "size_kb": size_kb,
            "aes_time_ms": round(avg_aes_ms, 3),
            "aes_throughput_kb_s": round(aes_throughput, 1),
            "blowfish_time_ms": round(avg_bf_ms, 3),
            "blowfish_throughput_kb_s": round(bf_throughput, 1),
        })

    return jsonify({"success": True, "benchmark_data": results})
