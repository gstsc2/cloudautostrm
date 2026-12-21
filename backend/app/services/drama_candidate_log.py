"""以局部编号关联各门结果。只输出受控字段，禁止透传分享数据。"""
import re

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry


def safe_log(text):
    if not text:
        return text
    text = re.sub(r"(?i)https?://[^\s<>\"']+", "[分享链接已隐藏]", text)
    text = re.sub(r"(?i)(?:[?&]?(?:pwd|password|share_pwd)|提取码)\s*[:：=]?\s*[^\s&]+", "[已隐藏]", text)
    return scrub_sensitive_text(text, max_len=max(240, len(text) * 2))


def reason_text(code, fallback):
    return {
        "season_unconfirmed": "预览成功，但无法确认所属季号（未自动切换）",
        "season_mismatch": "目标季号不符",
        "target_file_missing": "未确认目标正片或分段",
        "insufficient_work_evidence": "缺少独立作品名证据",
        "candidate_verified": "已通过核验",
    }.get(code, safe_log(fallback))


class CandidateLog:
    def __init__(self, suggestions):
        self.rows = {}
        self.entered = set()
        self.previewed = set()
        for item in suggestions:
            url = item["shareurl"]
            self.rows[url] = dict(candidate_ref=f"C{len(self.rows) + 1}",
                                  drive_type=AdapterRegistry.detect_drive_type(url) or "unknown",
                                  preview_video_count=0, season_source="unconfirmed",
                                  stopped_stage="schedule", reason_code="not_previewed", reason_text="未安排预览")

    def preview(self, url, preview):
        self.previewed.add(url)
        self.rows[url].update(preview_video_count=int(getattr(preview, "video_count", 0) or 0),
                              stopped_stage="preview", reason_code="preview_unavailable",
                              reason_text="未获得可用的正片预览")

    def gate(self, url, season_source, check):
        self.entered.add(url)
        stage = "gate3_season_check" if check.reason_code.startswith("season_") else "gate3_identity"
        self.rows[url].update(season_source=season_source, stopped_stage=stage,
                              reason_code=check.reason_code, reason_text=reason_text(check.reason_code, check.reason_message))

    @staticmethod
    def log_skipped(db, task, trigger, reason, detail):
        from app.services.operation_logs import write_operation_log

        write_operation_log(db, module="drama_auto_search", action=reason, status="skipped", trigger=trigger,
                            target_type="task", target_id=str(getattr(task, "id", "") or ""),
                            target_name=str(getattr(task, "taskname", "") or ""),
                            summary="预览未找到可替换的候选", detail=detail)

    def detail(self, dispositions):
        passed = 0
        for url, row in self.rows.items():
            code = dispositions.get(url, {}).get("disposition")
            if code in {"candidate_verified", "queued", "replaced"}:
                passed += 1
                row.update(stopped_stage="passed", reason_code=code, reason_text="已通过核验")
            elif code == "account_unavailable":
                row.update(stopped_stage="binding", reason_code=code, reason_text="无可用目标账号或保存路径")
            elif code in {"downgrade_blocked", "not_higher"}:
                row.update(stopped_stage="quality", reason_code=code, reason_text="未满足换链质量或进度要求")
        return dict(summary=dict(found=len(self.rows), previewed=len(self.previewed),
                                 entered_gate3=len(self.entered), passed=passed,
                                 skipped_or_rejected=len(self.rows) - passed),
                    candidates=list(self.rows.values()))
