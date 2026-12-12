#!/usr/bin/env python3
"""
AEGIS-PERIMETER OS - Edge-AI Perimeter Defense & Anti-Sabotage Engine
License: MIT / CC0-1.0 (Open-Source Public Good)
Description:
    Air-gapped perimeter monitoring engine for defense manufacturing sites.
    Detects unauthorized fence-line loitering (reconnaissance), perimeter
    breaches, and sudden thermal spikes (arson/incendiary attempts), while
    applying GDPR privacy masks over adjacent civilian zones.
"""

import cv2
import json
import time
import math
import sqlite3
import logging
import hashlib
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple, Dict, Optional
import numpy as np

# Configure structured local logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("AEGIS-PERIMETER")


@dataclass
class PerimeterAlert:
    alert_id: str
    timestamp_utc: str
    camera_id: str
    sector_name: str
    alert_type: str          # LOITERING_RECON | PERIMETER_BREACH | THERMAL_ANOMALY | CAMERA_TAMPER
    severity: str            # LOW | MEDIUM | HIGH | CRITICAL
    confidence: float
    object_id: Optional[int]
    dwell_seconds: float
    snapshot_path: str
    evidence_sha256: str


class AuditDatabase:
    """Tamper-evident local SQLite storage for guard dispatch and legal forensics."""

    def __init__(self, db_path: str = "aegis_audit.db"):
        self.db_path = db_path
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    timestamp_utc TEXT NOT NULL,
                    camera_id TEXT NOT NULL,
                    sector_name TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    object_id INTEGER,
                    dwell_seconds REAL,
                    snapshot_path TEXT,
                    evidence_sha256 TEXT NOT NULL,
                    acknowledged_by TEXT DEFAULT NULL
                )
            """)
            conn.commit()

    def record_alert(self, alert: PerimeterAlert) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT OR IGNORE INTO alerts (
                    alert_id, timestamp_utc, camera_id, sector_name,
                    alert_type, severity, confidence, object_id,
                    dwell_seconds, snapshot_path, evidence_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                alert.alert_id, alert.timestamp_utc, alert.camera_id,
                alert.sector_name, alert.alert_type, alert.severity,
                alert.confidence, alert.object_id, alert.dwell_seconds,
                alert.snapshot_path, alert.evidence_sha256
            ))
            conn.commit()


class CentroidTracker:
    """Lightweight multi-object tracker to measure fence-line dwell time."""

    def __init__(self, max_disappeared: int = 30, max_distance: float = 80.0):
        self.next_object_id = 1
        self.objects: Dict[int, Tuple[int, int]] = {}
        self.first_seen: Dict[int, float] = {}
        self.disappeared: Dict[int, int] = {}
        self.max_disappeared = max_disappeared
        self.max_distance = max_distance

    def register(self, centroid: Tuple[int, int]) -> int:
        obj_id = self.next_object_id
        self.objects[obj_id] = centroid
        self.first_seen[obj_id] = time.time()
        self.disappeared[obj_id] = 0
        self.next_object_id += 1
        return obj_id

    def deregister(self, obj_id: int) -> None:
        del self.objects[obj_id]
        del self.first_seen[obj_id]
        del self.disappeared[obj_id]

    def update(self, centroids: List[Tuple[int, int]]) -> Dict[int, Tuple[Tuple[int, int], float]]:
        now = time.time()
        if len(centroids) == 0:
            for obj_id in list(self.disappeared.keys()):
                self.disappeared[obj_id] += 1
                if self.disappeared[obj_id] > self.max_disappeared:
                    self.deregister(obj_id)
            return {oid: (c, now - self.first_seen[oid]) for oid, c in self.objects.items()}

        if len(self.objects) == 0:
            for c in centroids:
                self.register(c)
        else:
            object_ids = list(self.objects.keys())
            object_centroids = list(self.objects.values())

            used_rows = set()
            used_cols = set()

            pairs = []
            for r, oc in enumerate(object_centroids):
                for c_idx, nc in enumerate(centroids):
                    dist = math.hypot(oc[0] - nc[0], oc[1] - nc[1])
                    pairs.append((dist, r, c_idx))
            pairs.sort(key=lambda x: x[0])

            for dist, r, c_idx in pairs:
                if r in used_rows or c_idx in used_cols:
                    continue
                if dist > self.max_distance:
                    continue
                obj_id = object_ids[r]
                self.objects[obj_id] = centroids[c_idx]
                self.disappeared[obj_id] = 0
                used_rows.add(r)
                used_cols.add(c_idx)

            for r in range(len(object_centroids)):
                if r not in used_rows:
                    obj_id = object_ids[r]
                    self.disappeared[obj_id] += 1
                    if self.disappeared[obj_id] > self.max_disappeared:
                        self.deregister(obj_id)

            for c_idx in range(len(centroids)):
                if c_idx not in used_cols:
                    self.register(centroids[c_idx])

        return {oid: (c, now - self.first_seen[oid]) for oid, c in self.objects.items()}


class AegisPerimeterEngine:
    """
    Core Edge-AI processing pipeline for a perimeter camera sector.
    Supports pluggable ONNX/YOLO detectors while providing a self-contained
    fallback motion/contour + thermal hotspot detector for zero-dependency testing.
    """

    def __init__(self, config: dict, audit_db: AuditDatabase):
        self.config = config
        self.camera_id = config["camera_id"]
        self.sector_name = config["sector_name"]
        self.buffer_polygon = np.array(config["buffer_zone_polygon"], dtype=np.int32)
        self.restricted_polygon = np.array(config["restricted_zone_polygon"], dtype=np.int32)
        self.privacy_masks = [np.array(p, dtype=np.int32) for p in config.get("privacy_mask_polygons", [])]

        self.loiter_threshold_sec = config.get("loiter_threshold_sec", 15.0)
        self.thermal_spike_threshold = config.get("thermal_spike_threshold", 240)
        self.evidence_dir = Path(config.get("evidence_dir", "./evidence"))
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

        self.audit_db = audit_db
        self.tracker = CentroidTracker()
        self.bg_subtractor = cv2.createBackgroundSubtractorMOG2(history=500, varThreshold=36, detectShadows=True)
        self.alert_cooldown: Dict[str, float] = {}

    def apply_privacy_masks(self, frame: np.ndarray) -> np.ndarray:
        """Blurs adjacent civilian industrial park / public road regions."""
        masked = frame.copy()
        for poly in self.privacy_masks:
            mask = np.zeros(frame.shape[:2], dtype=np.uint8)
            cv2.fillPoly(mask, [poly], 255)
            blurred = cv2.GaussianBlur(masked, (51, 51), 0)
            masked = np.where(mask[:, :, None] == 255, blurred, masked)
        return masked

    @staticmethod
    def point_in_zone(point: Tuple[int, int], polygon: np.ndarray) -> bool:
        return cv2.pointPolygonTest(polygon, (float(point[0]), float(point[1])), False) >= 0

    def detect_thermal_anomalies(self, thermal_frame: np.ndarray) -> List[Tuple[int, int, int, int]]:
        """Detects sudden high-intensity thermal signatures (e.g., flare, Molotov, arson ignition)."""
        gray = cv2.cvtColor(thermal_frame, cv2.COLOR_BGR2GRAY) if len(thermal_frame.shape) == 3 else thermal_frame
        _, hot_mask = cv2.threshold(gray, self.thermal_spike_threshold, 255, cv2.THRESH_BINARY)
        contours, _ = cv2.findContours(hot_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        hotspots = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if 150 <= area <= 25000:
                x, y, w, h = cv2.boundingRect(cnt)
                cx, cy = x + w // 2, y + h // 2
                if self.point_in_zone((cx, cy), self.buffer_polygon) or self.point_in_zone((cx, cy), self.restricted_polygon):
                    hotspots.append((x, y, w, h))
        return hotspots

    def detect_moving_entities(self, frame: np.ndarray) -> List[Tuple[int, int, int, int]]:
        """
        Detects human-scale moving entities.
        In production, replace or augment with YOLOv8/v11 ONNX person + camera/phone pose model.
        """
        fg_mask = self.bg_subtractor.apply(frame)
        _, fg_mask = cv2.threshold(fg_mask, 200, 255, cv2.THRESH_BINARY)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN, kernel)
        fg_mask = cv2.dilate(fg_mask, kernel, iterations=2)

        contours, _ = cv2.findContours(fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes = []
        for cnt in contours:
            area = cv2.contourArea(cnt)
            if 900 <= area <= 60000:
                x, y, w, h = cv2.boundingRect(cnt)
                aspect_ratio = h / float(w + 1e-5)
                if 0.8 <= aspect_ratio <= 4.5:  # Human silhouette filter
                    boxes.append((x, y, w, h))
        return boxes

    def _emit_alert(
        self,
        frame: np.ndarray,
        alert_type: str,
        severity: str,
        confidence: float,
        object_id: Optional[int] = None,
        dwell_seconds: float = 0.0
    ) -> Optional[PerimeterAlert]:
        cooldown_key = f"{alert_type}:{object_id}"
        now = time.time()
        if now - self.alert_cooldown.get(cooldown_key, 0.0) < 20.0:
            return None
        self.alert_cooldown[cooldown_key] = now

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        alert_id = f"{self.camera_id}_{alert_type}_{ts}_{object_id or 0}"
        snapshot_file = self.evidence_dir / f"{alert_id}.jpg"
        cv2.imwrite(str(snapshot_file), frame)

        sha256_hash = hashlib.sha256(snapshot_file.read_bytes()).hexdigest()

        alert = PerimeterAlert(
            alert_id=alert_id,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            camera_id=self.camera_id,
            sector_name=self.sector_name,
            alert_type=alert_type,
            severity=severity,
            confidence=round(confidence, 3),
            object_id=object_id,
            dwell_seconds=round(dwell_seconds, 1),
            snapshot_path=str(snapshot_file),
            evidence_sha256=sha256_hash
        )
        self.audit_db.record_alert(alert)
        logger.warning("DISPATCH ALERT -> %s", json.dumps(asdict(alert)))
        return alert

    def process_frame(
        self,
        optical_frame: np.ndarray,
        thermal_frame: Optional[np.ndarray] = None
    ) -> Tuple[np.ndarray, List[PerimeterAlert]]:
        """Processes a synchronized optical (+ optional thermal) frame pair."""
        safe_frame = self.apply_privacy_masks(optical_frame)
        annotated = safe_frame.copy()
        emitted_alerts: List[PerimeterAlert] = []

        # Draw perimeter zones on operator console feed
        cv2.polylines(annotated, [self.buffer_polygon], True, (0, 215, 255), 2)
        cv2.polylines(annotated, [self.restricted_polygon], True, (0, 0, 255), 2)

        # 1. Optical Entity Tracking & Anti-Reconnaissance Dwell Analysis
        boxes = self.detect_moving_entities(safe_frame)
        centroids = [(x + w // 2, y + h) for (x, y, w, h) in boxes]  # Foot-point grounding
        tracked = self.tracker.update(centroids)

        for obj_id, (foot_pt, dwell_sec) in tracked.items():
            in_restricted = self.point_in_zone(foot_pt, self.restricted_polygon)
            in_buffer = self.point_in_zone(foot_pt, self.buffer_polygon)

            color = (0, 255, 0)
            if in_restricted:
                color = (0, 0, 255)
                alert = self._emit_alert(
                    annotated, "PERIMETER_BREACH", "CRITICAL", 0.95, obj_id, dwell_sec
                )
                if alert:
                    emitted_alerts.append(alert)
            elif in_buffer and dwell_sec >= self.loiter_threshold_sec:
                color = (0, 140, 255)
                alert = self._emit_alert(
                    annotated, "LOITERING_RECON", "HIGH", 0.88, obj_id, dwell_sec
                )
                if alert:
                    emitted_alerts.append(alert)

            cv2.circle(annotated, foot_pt, 6, color, -1)
            cv2.putText(
                annotated,
                f"ID:{obj_id} Dwell:{dwell_sec:.1f}s",
                (foot_pt[0] - 40, foot_pt[1] - 12),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2
            )

        # 2. Thermal / Arson Spike Detection
        if thermal_frame is not None:
            hotspots = self.detect_thermal_anomalies(thermal_frame)
            for (hx, hy, hw, hh) in hotspots:
                cv2.rectangle(annotated, (hx, hy), (hx + hw, hy + hh), (0, 0, 255), 3)
                cv2.putText(
                    annotated, "THERMAL/IGNITION ALERT", (hx, hy - 8),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2
                )
                alert = self._emit_alert(
                    annotated, "THERMAL_ANOMALY", "CRITICAL", 0.92, None, 0.0
                )
                if alert:
                    emitted_alerts.append(alert)

        return annotated, emitted_alerts


if __name__ == "__main__":
    # Example Sector Configuration (e.g., Defense Plant adjacent to Civilian Industrial Park)
    sample_config = {
        "camera_id": "CAM-NORTH-04",
        "sector_name": "North Fence - Adjacent Industrial Park Boundary",
        "loiter_threshold_sec": 12.0,
        "thermal_spike_threshold": 235,
        "evidence_dir": "./aegis_evidence",
        # Polygon coordinates (x, y) in frame space
        "buffer_zone_polygon": [[100, 220], [540, 220], [580, 340], [60, 340]],
        "restricted_zone_polygon": [[80, 341], [560, 341], [620, 470], [20, 470]],
        "privacy_mask_polygons": [[[0, 0], [640, 0], [640, 140], [0, 140]]]  # Masks public road
    }

    db = AuditDatabase("aegis_audit.db")
    engine = AegisPerimeterEngine(sample_config, db)
    logger.info("AEGIS-PERIMETER OS initialized for sector: %s", sample_config["sector_name"])
