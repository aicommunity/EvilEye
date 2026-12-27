#!/usr/bin/env python3
"""
Labeling Manager for saving object detection and tracking labels to JSON files.
"""

import json
import os
import datetime
import time
import weakref
import atexit
from typing import Dict, List, Any
from threading import Thread, Lock, Event, BoundedSemaphore
from tempfile import NamedTemporaryFile
from ..core.logger import get_module_logger


class LabelingManager:
    """
    Manages saving object detection and tracking labels to JSON files.
    
    Creates and maintains two JSON files:
    - objects_found.json: For objects detected for the first time
    - objects_lost.json: For objects that were lost (tracking ended)
    """

    _instances: "weakref.WeakSet[LabelingManager]" = weakref.WeakSet()

    def __init__(self, base_dir: str = 'EvilEyeData', cameras_params: list = None, preload_data: bool = True, *,
                 max_pending: int = 4096):
        """
        Initialize the labeling manager.
        
        Args:
            base_dir: Base directory for saving labels and images
            cameras_params: List of camera parameters for source name mapping
            preload_data: Whether to pre-load existing data on initialization (default: True)
                          Set to False to avoid potential hangs during initialization
        """
        self.logger = get_module_logger("labeling_manager")
        self.base_dir = base_dir
        self.detections_dir = os.path.join(base_dir, 'Detections')
        self.cameras_params = cameras_params or []

        # Current date for file naming
        self.current_date = datetime.date.today()
        self.date_str = self.current_date.strftime('%Y-%m-%d')

        # Create date-specific directory
        self.current_day_dir = os.path.join(self.detections_dir, self.date_str)
        metadata_dir = os.path.join(self.current_day_dir, 'Metadata')

        # File paths - in Metadata subdirectory
        self.found_labels_file = os.path.join(metadata_dir, 'objects_found.json')
        self.lost_labels_file = os.path.join(metadata_dir, 'objects_lost.json')

        # File locks to prevent simultaneous read/write access
        self.found_file_lock = Lock()
        self.lost_file_lock = Lock()

        # A failed mount or full disk must not prevent capture from starting.
        self._read_slots = BoundedSemaphore(2)
        self._wake = Event()
        self.max_pending = max(1, int(max_pending))
        self.rejected = 0
        self.write_failures = 0
        self.last_error = None
        self._retry_after = 0.0
        self._flush_lock = Lock()
        self._needs_init = not self._init_label_files()

        # Buffering configuration
        self.buffer_size = 100  # Save when buffer reaches this size
        self.save_interval = 30  # Save every N seconds
        self.found_buffer = []
        self.lost_buffer = []
        self.last_save_time = time.time()
        self.running = True
        self.buffer_lock = Lock()

        # Pre-load existing data into buffers to avoid clearing files (optional)
        # This can be disabled to avoid hangs during initialization
        if preload_data:
            try:
                self._preload_existing_data()
            except Exception as e:
                self.logger.warning(f"Warning: Failed to pre-load existing data: {e}")
                self.logger.info("Continuing with fresh start")

        # Инъекция class_mapping от Controller (явная инициализация вместо hasattr)
        self.class_mapping: dict = {}

        # Start background save thread
        self.save_thread = Thread(target=self._save_worker, daemon=True)
        self.save_thread.start()
        try:
            LabelingManager._instances.add(self)
        except Exception:
            pass

    @classmethod
    def shutdown_all(cls) -> None:
        """Best-effort shutdown of all created managers (used in tests)."""
        try:
            managers = list(cls._instances)
        except Exception:
            return
        for m in managers:
            try:
                m.stop()
            except Exception:
                pass

    def _init_label_files(self):
        """Initialize JSON label files if they don't exist."""

        ready = True
        # os.path.exists also returns False for unreadable files.
        def missing(path):
            nonlocal ready
            try:
                os.stat(path)
            except FileNotFoundError:
                return True
            except OSError as exc:
                self._write_failure(exc)
                ready = False
            return False

        if missing(self.found_labels_file):
            found_data = {
                "metadata": {
                    "version": "1.0",
                    "created": datetime.datetime.now().isoformat(),
                    "description": "Object detection labels - objects found for the first time",
                    "total_objects": 0
                },
                "objects": []
            }
            ready = self._save_json(self.found_labels_file, found_data, self.found_file_lock) and ready

        # Initialize objects_lost.json
        if missing(self.lost_labels_file):
            lost_data = {
                "metadata": {
                    "version": "1.0",
                    "created": datetime.datetime.now().isoformat(),
                    "description": "Object tracking labels - objects that were lost",
                    "total_objects": 0
                },
                "objects": []
            }
            ready = self._save_json(self.lost_labels_file, lost_data, self.lost_file_lock) and ready

        return ready

    def _load_json(self, file_path: str, file_lock: Lock = None, timeout: float = 5.0) -> Dict[str, Any]:
        """Only an absent file is an empty journal. Never mask a failed read."""
        if file_lock is None:
            return self._load_json_internal(file_path, timeout=timeout)
        if not file_lock.acquire(timeout=min(timeout, 1.0)):
            raise TimeoutError(f"Journal lock timeout: {file_path}")
        try:
            return self._load_json_internal(file_path, timeout=timeout)
        finally:
            file_lock.release()

    def _load_json_internal(self, file_path: str, timeout: float = 5.0) -> Dict[str, Any]:
        # A blocked network filesystem cannot be interrupted. Bound the number
        # of readers still waiting on it even during a prolonged outage.
        if not self._read_slots.acquire(blocking=False):
            raise TimeoutError("Previous journal reads still pending")
        result = []

        def read_file():
            try:
                with open(file_path, encoding="utf-8") as source:
                    result.append(json.load(source))
            except FileNotFoundError:
                result.append({"objects": []})
            except Exception as exc:
                result.append(exc)
            finally:
                self._read_slots.release()

        thread = Thread(target=read_file, daemon=True)
        try:
            thread.start()
        except Exception:
            self._read_slots.release()
            raise
        thread.join(timeout=timeout)
        if thread.is_alive() or not result:
            raise TimeoutError(f"File read timeout: {file_path}")
        data = result[0]
        if isinstance(data, Exception):
            raise data
        if not isinstance(data, dict) or not isinstance(data.get("objects"), list):
            raise ValueError(f"Invalid object journal: {file_path}")
        return data

    def _save_json(self, file_path: str, data: Dict[str, Any], file_lock: Lock = None):
        """Save JSON file safely with optional file locking."""
        if file_lock:
            file_lock.acquire()
            try:
                return self._save_json_internal(file_path, data)
            finally:
                file_lock.release()
        else:
            return self._save_json_internal(file_path, data)

    def _save_json_internal(self, file_path: str, data: Dict[str, Any]):
        """Publish only a complete file, with a private temporary path."""
        temp_file = None
        try:
            directory = os.path.dirname(file_path) or "."
            os.makedirs(directory, exist_ok=True)
            with NamedTemporaryFile(mode="w", dir=directory, suffix=".tmp",
                                    encoding="utf-8", delete=False) as target:
                temp_file = target.name
                json.dump(data, target, indent=2, ensure_ascii=False)
            os.replace(temp_file, file_path)
            return True
        except Exception as exc:
            self._write_failure(exc)
            if temp_file:
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            return False

    def _write_failure(self, error):
        self.write_failures += 1
        self.last_error = f"{type(error).__name__}: {error}"
        self.logger.error("Object journal not saved: %s", self.last_error)

    def get_runtime_stats(self):
        with self.buffer_lock:
            return {
                "pending_found": len(self.found_buffer), "pending_lost": len(self.lost_buffer),
                "max_pending_per_kind": self.max_pending, "rejected": self.rejected,
                "write_failures": self.write_failures, "last_error": self.last_error,
                "degraded": self.last_error is not None or not self.save_thread.is_alive(),
            }

    def _update_metadata(self, data: Dict[str, Any], total_objects: int):
        """Update metadata in label data."""
        # Ensure metadata exists
        if "metadata" not in data:
            data["metadata"] = {
                "version": "1.0",
                "created": datetime.datetime.now().isoformat(),
                "description": "Object detection labels",
                "total_objects": 0
            }

        data["metadata"]["last_updated"] = datetime.datetime.now().isoformat()
        data["metadata"]["total_objects"] = total_objects

    def _append(self, buffer, row) -> bool:
        with self.buffer_lock:
            if len(buffer) >= self.max_pending:
                self.rejected += 1
                self.last_error = "Object journal buffer full"
                if self.rejected == 1 or self.rejected % 1000 == 0:
                    self.logger.error("Object journal full, rejected %d rows", self.rejected)
                return False
            buffer.append(row)
            if len(buffer) >= self.buffer_size and time.monotonic() >= self._retry_after:
                self._wake.set()
        return True

    def add_object_found(self, object_data: Dict[str, Any]) -> bool:
        return self._append(self.found_buffer, object_data)

    def add_object_lost(self, object_data: Dict[str, Any]) -> bool:
        return self._append(self.lost_buffer, object_data)

    def _save_found_buffer(self):
        return self._flush(self.found_buffer, self.found_file_lock, lost=False)

    def _save_lost_buffer(self):
        return self._flush(self.lost_buffer, self.lost_file_lock, lost=True)

    def _flush(self, buffer, file_lock, *, lost):
        # A single writer owns the entire read/merge/replace. Keep the pending
        # prefix in the bounded buffer until every corresponding day is saved.
        if not file_lock.acquire(timeout=1):
            self._write_failure(TimeoutError("Journal writer busy"))
            return False
        try:
            with self.buffer_lock:
                pending = list(buffer)
            groups = {}
            retry = []
            for row in pending:
                try:
                    day = self._date_str_from_label(row, lost=lost)
                    groups.setdefault(day, []).append(row)
                except Exception as exc:
                    self._write_failure(exc)
                    retry.append(row)
            for day, batch in groups.items():
                try:
                    path = self._metadata_files_for_date(day)[int(lost)]
                    data = self._load_json(path)
                    rows = data["objects"]
                    seen = {self._identity(row, lost) for row in rows}
                    for row in batch:
                        key = self._identity(row, lost)
                        if key not in seen:
                            rows.append(row)
                            seen.add(key)
                    self._update_metadata(data, len(rows))
                    if not self._save_json(path, data):
                        retry.extend(batch)
                except Exception as exc:
                    self._write_failure(exc)
                    retry.extend(batch)
            with self.buffer_lock:
                buffer[:len(pending)] = retry
            return not retry
        finally:
            file_lock.release()

    @staticmethod
    def _identity(row, lost):
        return (row.get("source_id", row.get("source_name")), row.get("object_id"),
                row.get("detected_timestamp" if lost else "timestamp"),
                row.get("lost_timestamp") if lost else None)

    def create_found_object_data(self, obj, image_width: int, image_height: int,
                                 image_filename: str, preview_filename: str) -> Dict[str, Any]:
        """
        Create object data dictionary for found objects.
        
        Args:
            obj: ObjectResult object
            image_width: Width of the image
            image_height: Height of the image
            image_filename: Name of the saved image file
            preview_filename: Name of the saved preview file, or empty on failure
            
        Returns:
            Dictionary with object data in labeling format
        """
        # Use absolute pixel coordinates for COCO compatibility
        bbox = obj.track.bounding_box
        pixel_bbox = {
            "x": int(bbox[0]),
            "y": int(bbox[1]),
            "width": int(bbox[2] - bbox[0]),
            "height": int(bbox[3] - bbox[1])
        }

        # Relative path to preview image (relative to image_dir)
        time_stamp_dt = self._timestamp_to_datetime(obj.time_stamp)
        timestamp_str = time_stamp_dt.isoformat() if time_stamp_dt else datetime.datetime.now().isoformat()
        date_str = self._date_str_for_obj(obj, lost=False)
        source_name = self._get_source_name(obj.source_id)

        object_data = {
            "object_id": obj.object_id,
            "frame_id": obj.frame_id,
            "timestamp": timestamp_str,
            "image_filename": os.path.join(
                'Detections',
                date_str,
                'Images',
                'FoundPreviews',
                preview_filename,
            ) if preview_filename else "",
            "frame_filename": os.path.join("Detections", date_str, "Images", "FoundFrames",
                                           image_filename) if image_filename else "",
            "bounding_box": pixel_bbox,
            "confidence": float(obj.track.confidence),
            "class_id": obj.class_id,
            "class_name": self._get_class_name(obj.class_id),
            "source_id": obj.source_id,
            "source_name": source_name,
            "track_id": obj.track.track_id,
            "global_id": getattr(obj, 'global_id', None)
        }
        media_pts = getattr(obj, "media_pts_sec", None)
        if media_pts is not None:
            object_data["media_pts_sec"] = float(media_pts)
        pts_ns = getattr(obj, "pts_ns", None)
        if pts_ns is not None:
            object_data["pts_ns"] = int(pts_ns)

        # Добавляем атрибуты, если они есть
        if hasattr(obj, 'attributes') and obj.attributes:
            object_data["attributes"] = {}
            for attr_name, attr_data in obj.attributes.items():
                if isinstance(attr_data, dict):
                    object_data["attributes"][attr_name] = {
                        "state": attr_data.get("state", "none"),
                        "confidence_smooth": float(attr_data.get("confidence_smooth", 0.0)),
                        "frames_present": int(attr_data.get("frames_present", 0)),
                        "total_time_ms": int(attr_data.get("total_time_ms", 0)),
                        "enter_count": int(attr_data.get("enter_count", 0)),
                        "last_seen_ts": attr_data.get("last_seen_ts")
                    }

        return object_data

    def _timestamp_to_datetime(self, timestamp):
        """
        Convert timestamp (float or datetime) to datetime object.
        
        Args:
            timestamp: Can be float (Unix timestamp) or datetime object or None
            
        Returns:
            datetime object or None
        """
        from evileye.core.event_time import datetime_from_ts

        return datetime_from_ts(timestamp)

    def _date_str_for_obj(self, obj, *, lost: bool = False) -> str:
        from evileye.core.event_time import date_folder_from_ts

        if lost:
            ts = getattr(obj, "time_lost", None) or getattr(obj, "time_stamp", None)
        else:
            ts = getattr(obj, "time_stamp", None)
        return date_folder_from_ts(ts)

    def _date_str_from_label(self, object_data: Dict[str, Any], *, lost: bool = False) -> str:
        from evileye.core.event_time import date_folder_from_ts

        if lost:
            ts = object_data.get("lost_timestamp") or object_data.get("detected_timestamp")
        else:
            ts = object_data.get("timestamp")
        return date_folder_from_ts(ts)

    def _metadata_files_for_date(self, date_str: str) -> tuple[str, str]:
        day_dir = os.path.join(self.detections_dir, date_str)
        metadata_dir = os.path.join(day_dir, "Metadata")
        os.makedirs(metadata_dir, exist_ok=True)
        return (
            os.path.join(metadata_dir, "objects_found.json"),
            os.path.join(metadata_dir, "objects_lost.json"),
        )

    def create_lost_object_data(self, obj, image_width: int, image_height: int,
                                image_filename: str, preview_filename: str) -> Dict[str, Any]:
        """
        Create object data dictionary for lost objects.
        
        Args:
            obj: ObjectResult object
            image_width: Width of the image
            image_height: Height of the image
            image_filename: Name of the saved image file
            preview_filename: Name of the saved preview file, or empty on failure
            
        Returns:
            Dictionary with object data in labeling format
        """
        # Use absolute pixel coordinates for COCO compatibility
        bbox = obj.track.bounding_box
        pixel_bbox = {
            "x": int(bbox[0]),
            "y": int(bbox[1]),
            "width": int(bbox[2] - bbox[0]),
            "height": int(bbox[3] - bbox[1])
        }

        # Relative path to preview image (relative to image_dir)
        relative_image_path = os.path.join(
            'Detections',
            self._date_str_for_obj(obj, lost=True),
            'Images',
            'LostPreviews',
            preview_filename,
        )

        # Get source name from cameras params if available
        source_name = self._get_source_name(obj.source_id)

        # Convert timestamps to datetime if needed
        time_detected_dt = self._timestamp_to_datetime(obj.time_detected)
        time_lost_dt = self._timestamp_to_datetime(obj.time_lost)
        detected_timestamp_str = time_detected_dt.isoformat() if time_detected_dt else datetime.datetime.now().isoformat()
        lost_timestamp_str = time_lost_dt.isoformat() if time_lost_dt else datetime.datetime.now().isoformat()

        object_data = {
            "object_id": obj.object_id,
            "frame_id": obj.frame_id,
            "detected_timestamp": detected_timestamp_str,
            "lost_timestamp": lost_timestamp_str,
            "image_filename": relative_image_path if preview_filename else "",
            "frame_filename": os.path.join("Detections", self._date_str_for_obj(obj, lost=True),
                                           "Images", "LostFrames", image_filename) if image_filename else "",
            "bounding_box": pixel_bbox,
            "confidence": float(obj.track.confidence),
            "class_id": obj.class_id,
            "class_name": self._get_class_name(obj.class_id),
            "source_id": obj.source_id,
            "source_name": source_name,
            "track_id": obj.track.track_id,
            "global_id": getattr(obj, 'global_id', None),
            "lost_frames": obj.lost_frames
        }
        media_pts = getattr(obj, "media_pts_sec", None)
        if media_pts is not None:
            object_data["media_pts_sec"] = float(media_pts)
        pts_ns = getattr(obj, "pts_ns", None)
        if pts_ns is not None:
            object_data["pts_ns"] = int(pts_ns)

        # Добавляем атрибуты, если они есть
        if hasattr(obj, 'attributes') and obj.attributes:
            object_data["attributes"] = {}
            for attr_name, attr_data in obj.attributes.items():
                if isinstance(attr_data, dict):
                    object_data["attributes"][attr_name] = {
                        "state": attr_data.get("state", "none"),
                        "confidence_smooth": float(attr_data.get("confidence_smooth", 0.0)),
                        "frames_present": int(attr_data.get("frames_present", 0)),
                        "total_time_ms": int(attr_data.get("total_time_ms", 0)),
                        "enter_count": int(attr_data.get("enter_count", 0)),
                        "last_seen_ts": attr_data.get("last_seen_ts")
                    }

        return object_data

    def _get_class_name(self, class_id: int) -> str:
        """
        Get class name from class ID.
        
        Args:
            class_id: Class ID
            
        Returns:
            Class name string
        """
        # Use class_mapping if available
        if self.class_mapping:
            for name, cid in self.class_mapping.items():
                if cid == class_id:
                    return name
            return f"class_{class_id}"

        # Fallback to default COCO classes for backward compatibility
        coco_classes = [
            "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
            "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
            "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
            "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
            "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
            "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
            "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake",
            "chair", "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop",
            "mouse", "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
            "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush"
        ]

        if 0 <= class_id < len(coco_classes):
            return coco_classes[class_id]
        else:
            return f"class_{class_id}"

    def _get_source_name(self, source_id: int) -> str:
        """
        Get source name from source ID using cameras parameters.
        
        Args:
            source_id: Source ID
            
        Returns:
            Source name or default name if not found
        """
        for camera in self.cameras_params:
            if source_id in camera.get('source_ids', []):
                id_idx = camera['source_ids'].index(source_id)
                source_names = camera.get('source_names', [])
                if id_idx < len(source_names):
                    return source_names[id_idx]
        return f"camera_{source_id}"

    def get_statistics(self) -> Dict[str, Any]:
        """
        Get statistics about saved labels.
        
        Returns:
            Dictionary with statistics
        """
        found_data = self._load_json(self.found_labels_file, self.found_file_lock)
        lost_data = self._load_json(self.lost_labels_file, self.lost_file_lock)
        with self.buffer_lock:
            found_buffered = len(self.found_buffer)
            lost_buffered = len(self.lost_buffer)
        save_alive = False
        try:
            save_alive = bool(self.save_thread and self.save_thread.is_alive())
        except Exception:
            save_alive = False
        found_mtime_age = None
        try:
            if os.path.isfile(self.found_labels_file):
                found_mtime_age = time.time() - os.path.getmtime(self.found_labels_file)
        except OSError:
            found_mtime_age = None

        return {
            "found_objects": len(found_data.get("objects", [])),
            "lost_objects": len(lost_data.get("objects", [])),
            "total_objects": len(found_data.get("objects", [])) + len(lost_data.get("objects", [])),
            "found_buffered": found_buffered,
            "lost_buffered": lost_buffered,
            "save_thread_alive": save_alive,
            "objects_found_mtime_age_sec": found_mtime_age,
            "found_labels_file": self.found_labels_file,
            "lost_labels_file": self.lost_labels_file,
            "date": self.date_str
        }

    def export_labels_for_training(self, output_dir: str = None) -> str:
        """
        Export labels in a format suitable for training.
        
        Args:
            output_dir: Output directory for training format
            
        Returns:
            Path to exported training data
        """
        if output_dir is None:
            output_dir = os.path.join(self.base_dir, 'training_data')

        os.makedirs(output_dir, exist_ok=True)

        # Load current data with file locks
        found_data = self._load_json(self.found_labels_file, self.found_file_lock)
        lost_data = self._load_json(self.lost_labels_file, self.lost_file_lock)

        # Combine all objects
        all_objects = found_data.get("objects", []) + lost_data.get("objects", [])

        # Create training format
        training_data = {
            "metadata": {
                "version": "1.0",
                "exported": datetime.datetime.now().isoformat(),
                "total_objects": len(all_objects),
                "found_objects": len(found_data.get("objects", [])),
                "lost_objects": len(lost_data.get("objects", []))
            },
            "objects": all_objects
        }

        # Save training data
        training_file = os.path.join(output_dir, f'{self.date_str}_training_labels.json')
        self._save_json(training_file, training_data)

        return training_file

    def _save_worker(self):
        """Background worker for periodic saving + writer-alive heartbeat."""
        while self.running:
            triggered = self._wake.wait(timeout=1)
            self._wake.clear()
            if not self.running:
                return
            if (triggered and time.monotonic() >= self._retry_after) or (
                    time.time() - self.last_save_time >= self.save_interval):
                self.flush_buffers()

    def _writer_alive_path(self, date_str: str | None = None) -> str:
        day = date_str or self.date_str
        meta = os.path.join(self.detections_dir, day, "Metadata")
        os.makedirs(meta, exist_ok=True)
        return os.path.join(meta, ".journal_writer_alive")

    def _touch_writer_alive(self) -> None:
        """Touch sidecar so monitors can tell quiet scene vs dead journal writer.

        objects_found.json mtime only moves when detections arrive; Streams keep
        writing overnight → false detection_stale. Alive sidecar updates every
        save_interval while LabelingManager.save_thread runs.
        """
        # Refresh current calendar day dir in case process crossed midnight.
        today = datetime.date.today().strftime("%Y-%m-%d")
        if today != self.date_str:
            self.current_date = datetime.date.today()
            self.date_str = today
            self.current_day_dir = os.path.join(self.detections_dir, self.date_str)
            metadata_dir = os.path.join(self.current_day_dir, "Metadata")
            self.found_labels_file = os.path.join(metadata_dir, "objects_found.json")
            self.lost_labels_file = os.path.join(metadata_dir, "objects_lost.json")
        path = self._writer_alive_path()
        now = time.time()
        try:
            os.utime(path, (now, now))
        except FileNotFoundError:
            with open(path, "a", encoding="utf-8"):
                pass
            os.utime(path, (now, now))

    def _save_all_buffers(self):
        found_ok = self._save_found_buffer()
        lost_ok = self._save_lost_buffer()
        return found_ok and lost_ok

    def flush_buffers(self):
        """A fresh heartbeat means all pending batches could be committed."""
        with self._flush_lock:
            ok = False
            try:
                if self._needs_init:
                    self._needs_init = not self._init_label_files()
                if self._save_all_buffers() and not self._needs_init:
                    self._touch_writer_alive()
                    self.last_error = None
                    ok = True
            except Exception as exc:
                self._write_failure(exc)
            self.last_save_time = time.time()
            self._retry_after = 0 if ok else time.monotonic() + self.save_interval
            return ok

    def stop(self):
        """Stop the background writer and perform a final synchronous flush."""
        self.running = False
        self._wake.set()
        if self.save_thread.is_alive():
            self.save_thread.join(timeout=5)
        return self.flush_buffers()

    def _preload_existing_data(self, timeout: float = 5.0):
        """
        Best-effort preload for compatibility with ObjectsHandler startup path.
        Returns maximum existing object_id or 0 when data is unavailable.
        """
        maximum = 0
        for path, lock in ((self.found_labels_file, self.found_file_lock),
                           (self.lost_labels_file, self.lost_file_lock)):
            try:
                rows = self._load_json(path, lock, timeout)["objects"]
                maximum = max(maximum, self._get_max_object_id(rows, []))
            except Exception as exc:
                self._write_failure(exc)
        return maximum

    @staticmethod
    def _get_max_object_id(found_objects, lost_objects):
        maximum = 0
        for rows in (found_objects, lost_objects):
            for row in rows:
                try:
                    maximum = max(maximum, int(row.get("object_id") or 0))
                except (TypeError, ValueError):
                    continue
        return maximum


atexit.register(LabelingManager.shutdown_all)
