"""
FaceTrack Pro — recognition.py
RetinaFace detection + ArcFace embedding + FAISS cosine search.

Bugs fixed in this version
───────────────────────────
FIX-R1  det_thresh kwarg TypeError on InsightFace 0.7+
        Old: app.prepare(det_thresh=0.5) → TypeError
        New: set det_thresh on the detection model object after prepare()

FIX-R2  Missing re-normalisation before FAISS search
        ArcFace returns normed_embedding but dtype conversion can
        introduce tiny norm drift. Explicit L2-norm before every search.

FIX-R3  RetinaFace bbox out-of-bounds crash
        Clips x1,y1,x2,y2 to frame dimensions before any slicing.

FIX-R4  Empty / corrupt frame crash in ONNX Runtime
        Guards frame shape and channel count before calling app.get().

FIX-R5  FAISS-meta desync → IndexError on meta[idx]
        Detects desync at load time and at every search result.
"""

import cv2
import numpy as np
import faiss
import json
import os
from typing import Optional, Tuple, List, Dict
from loguru import logger
from insightface.app import FaceAnalysis

from config import config


class RecognitionEngine:
    """
    Two-stage face AI pipeline:
      frame → RetinaFace detect → ArcFace embed → FAISS cosine search
    """

    def __init__(self):
        self.app:   FaceAnalysis = None
        self.index: faiss.Index  = None
        self.meta:  List[str]    = []   # employee_id list, index-aligned with FAISS
        self._load_models()
        self._load_index()

    # ── Model loading ──────────────────────────────────────────

    def _load_models(self):
        """
        FIX-R1: InsightFace 0.7+ does not accept det_thresh as a kwarg
        to prepare(). Setting it on the detection model object after
        prepare() is the correct approach.
        """
        logger.info(f"Loading InsightFace {config.model.model_pack}...")

        ctx_id   = config.model.gpu_id if config.model.use_gpu else -1
        self.app = FaceAnalysis(
            name=config.model.model_pack,
            root=config.model.models_dir,
            allowed_modules=["detection", "recognition"],
        )
        # FIX-R1: do NOT pass det_thresh here — it causes TypeError on 0.7+
        self.app.prepare(ctx_id=ctx_id, det_size=(320, 320))

        # FIX-R1: set det_thresh on the model object after prepare
        det_model = None
        for candidate in [
            "detection", "det_10g", "det_500m",
            "scrfd_500m", "retinaface_mnet025_v2",
        ]:
            det_model = self.app.models.get(candidate)
            if det_model is not None:
                break

        if det_model is None:
            # Fallback: find any model with det_thresh attribute
            for m in self.app.models.values():
                if hasattr(m, "det_thresh"):
                    det_model = m
                    break

        if det_model is not None:
            det_model.det_thresh = config.model.detection_threshold
            logger.info(f"det_thresh set to {config.model.detection_threshold}")
        else:
            logger.warning("Could not locate detection model for threshold — using default 0.5")

        device = f"GPU:{config.model.gpu_id}" if config.model.use_gpu else "CPU"
        logger.success(f"InsightFace ready on {device}")

    # ── FAISS index ────────────────────────────────────────────

    def _load_index(self):
        idx_path  = config.database.index_path
        meta_path = config.database.meta_path

        if not os.path.exists(idx_path) or not os.path.exists(meta_path):
            logger.warning("No FAISS index found. Run: python3 enroll.py --demo")
            self.index = faiss.IndexFlatIP(512)
            self.meta  = []
            return

        self.index = faiss.read_index(idx_path)
        with open(meta_path, encoding="utf-8") as f:
            self.meta = json.load(f)

        # FIX-R5: detect and repair FAISS-meta desync at load time
        if self.index.ntotal != len(self.meta):
            logger.error(
                f"FAISS-meta desync: index has {self.index.ntotal} vectors "
                f"but meta has {len(self.meta)} entries — truncating meta to match"
            )
            self.meta = self.meta[: self.index.ntotal]

        # Move index to GPU if available
        if config.model.use_gpu:
            try:
                if faiss.get_num_gpus() > 0:
                    res        = faiss.StandardGpuResources()
                    self.index = faiss.index_cpu_to_gpu(res, config.model.gpu_id, self.index)
                    logger.info("FAISS index moved to GPU")
            except Exception as e:
                logger.warning(f"FAISS GPU transfer failed ({e}) — running on CPU")

        logger.success(
            f"FAISS ready: {self.index.ntotal} embeddings | {len(self.meta)} faculty"
        )

    # ── Face detection ─────────────────────────────────────────

    def detect_faces(self, frame: np.ndarray) -> List[Dict]:
        """
        FIX-R4: Guard frame validity before ONNX Runtime call.
        FIX-R3: Clip returned bbox to frame dimensions.
        """
        # FIX-R4: reject empty or malformed frames
        if frame is None:
            return []
        if frame.ndim != 3 or frame.shape[2] != 3 or frame.size == 0:
            return []

        h, w = frame.shape[:2]

        try:
            faces = self.app.get(frame)
        except Exception as e:
            logger.error(f"RetinaFace inference error: {e}")
            return []

        results = []
        for face in faces:
            # FIX-R3: clip to frame bounds
            x1 = int(max(0, face.bbox[0]))
            y1 = int(max(0, face.bbox[1]))
            x2 = int(min(w - 1, face.bbox[2]))
            y2 = int(min(h - 1, face.bbox[3]))

            bw = x2 - x1
            bh = y2 - y1
            if bw <= 0 or bh <= 0:
                continue
            if min(bw, bh) < config.model.min_face_size:
                continue
            if face.normed_embedding is None:
                continue

            results.append({
                "bbox":       [x1, y1, x2, y2],
                "landmark":   face.kps,
                "embedding":  face.normed_embedding.astype(np.float32),
                "confidence": float(face.det_score),
            })

        return results

    # ── Face identification ────────────────────────────────────

    def identify(self, embedding: np.ndarray) -> Tuple[Optional[str], float]:
        """
        FIX-R2: Always re-normalise before FAISS IndexFlatIP search.
                dtype cast can introduce norm drift → wrong cosine scores.
        FIX-R5: Guard meta[idx] access against desync.
        """
        if self.index.ntotal == 0 or not self.meta:
            return None, 0.0

        # FIX-R2: explicit re-normalisation
        query = embedding.astype(np.float32).copy()
        norm  = np.linalg.norm(query)
        if norm < 1e-10:
            return None, 0.0
        query /= norm
        query  = query.reshape(1, -1)

        similarities, indices = self.index.search(query, k=2)
        sim = float(similarities[0][0])
        idx = int(indices[0][0])

        # Ambiguity check: if the runner-up is nearly as close as the best
        # match, this is exactly the situation that causes wrong-name
        # mismatches (two enrolled people with similar embeddings, or a
        # noisy/low-quality crop). Reject rather than confidently guess.
        if self.index.ntotal >= 2:
            sim2 = float(similarities[0][1])
            margin = sim - sim2
            if margin < config.model.min_margin:
                logger.debug(
                    f"Ambiguous match rejected: top1={sim:.3f} top2={sim2:.3f} "
                    f"margin={margin:.3f} (min required: {config.model.min_margin})"
                )
                return None, sim

        if sim >= config.model.recognition_threshold:
            # FIX-R5: safe meta access
            if 0 <= idx < len(self.meta):
                return self.meta[idx], sim
            else:
                logger.error(
                    f"FAISS-meta desync at search: idx={idx}, "
                    f"meta_len={len(self.meta)}"
                )

        return None, sim

    # ── Full frame pipeline ────────────────────────────────────

    def process_frame(self, frame: np.ndarray) -> Tuple[List[Dict], np.ndarray]:
        """
        Detect + identify all faces in one frame.
        Returns (face_data_list, annotated_frame).
        """
        annotated = frame.copy()
        faces     = self.detect_faces(frame)
        results   = []

        for face in faces:
            x1, y1, x2, y2  = face["bbox"]
            emp_id, sim      = self.identify(face["embedding"])

            results.append({
                "bbox":        face["bbox"],
                "confidence":  face["confidence"],
                "employee_id": emp_id,
                "similarity":  sim,
                "recognized":  emp_id is not None,
            })

            color = (
                config.display.color_recognized
                if emp_id else config.display.color_unknown
            )
            label = emp_id if emp_id else "Unknown"
            sub   = f"{sim:.0%}" if emp_id else f"sim={sim:.2f}"

            # Draw box + label
            cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)
            (tw, th), _ = cv2.getTextSize(
                label, cv2.FONT_HERSHEY_DUPLEX, 0.65, 1
            )
            cv2.rectangle(
                annotated, (x1, y1 - th - 12), (x1 + tw + 8, y1), color, -1
            )
            cv2.putText(
                annotated, label, (x1 + 4, y1 - 6),
                cv2.FONT_HERSHEY_DUPLEX, 0.65, (0, 0, 0), 1, cv2.LINE_AA,
            )
            cv2.putText(
                annotated, sub, (x1, y2 + 16),
                cv2.FONT_HERSHEY_SIMPLEX, 0.48, color, 1, cv2.LINE_AA,
            )

        return results, annotated

    def reload_index(self):
        """Hot-reload FAISS index after new enrolments without restarting."""
        logger.info("Reloading FAISS index...")
        self._load_index()
