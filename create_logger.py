import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

# 日志模块独立于 Config，导入时不会触发业务配置校验
DEFAULT_LOG_FILE = Path(__file__).resolve().parent / "logs" / "app.log"
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


def _resolve_log_file(log_file=None) -> Path:
    """解析日志路径：优先入参，其次环境变量，最后默认 logs/app.log。"""
    raw = log_file or os.getenv("log_file") or str(DEFAULT_LOG_FILE)
    return Path(raw).expanduser().resolve()


def setup_logger(name, log_file=None):
    """创建或更新命名日志器；文件日志使用轮转，避免长期运行无限增长。"""
    target = _resolve_log_file(log_file)
    target.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    formatter = logging.Formatter(LOG_FORMAT)

    # 控制台处理器只保留 INFO 及以上，文件记录 DEBUG 便于排查
    has_console = any(
        isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
        for handler in logger.handlers
    )
    if not has_console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler.setLevel(logging.INFO)
        logger.addHandler(console_handler)

    # 若已存在其他路径的文件处理器则替换，避免重复写多份日志或忽略新 log_file
    matched_handler = None
    for handler in list(logger.handlers):
        if not isinstance(handler, logging.FileHandler):
            continue
        try:
            current_path = Path(handler.baseFilename).resolve()
        except Exception:
            current_path = None
        if current_path == target:
            matched_handler = handler
        else:
            logger.removeHandler(handler)
            handler.close()

    if matched_handler is None:
        file_handler = RotatingFileHandler(
            target,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG)
        logger.addHandler(file_handler)

    return logger


logger = setup_logger("SmartVoyage")
