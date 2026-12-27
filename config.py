import os
from pathlib import Path
from dotenv import load_dotenv


project_root = str(Path(__file__).resolve().parent)

# 加载与本文件同目录的 .env，显式指定路径，避免受启动工作目录影响
load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")


class Config:
    def __init__(self):
        # 大模型配置（按组件校验，不在 Config 初始化时强制要求）
        self.base_url = os.getenv("llm_base_url")
        self.api_key = os.getenv("llm_api_key")
        self.model_name = os.getenv("llm_model_name")

        # 日志文件路径，默认放在项目根的 logs 目录下
        self.log_file = os.getenv("log_file") or str(Path(project_root) / "logs" / "app.log")

        # 意图分类
        self.intent = {
            "weather": "WeatherQueryAssistant",
            "flight": "TicketAssistant",
            "train": "TicketAssistant",
            "concert": "TicketAssistant",
            "order": "TicketAssistant",
            "car_rental": "TripAssistant",
            "tour_group": "TripAssistant",
            "insurance": "TripAssistant",
            "trip_order": "TripAssistant",
        }

        # 温度参数
        self.temperature = 0.1

        # 思考模式开关：Qwen3 这类混合推理模型默认会先输出一大段隐藏推理内容，
        # 单次请求要多等十到几十秒，而对话与结构化输出并不需要它。
        # 规则：显式配置优先；未配置时对 qwen3 系列默认关闭；其他模型不传该参数，
        # 避免不支持 enable_thinking 的服务商直接报 400。
        raw_thinking = (os.getenv("llm_enable_thinking", "") or "").strip().lower()
        self.llm_extra_body = {}
        if raw_thinking in {"1", "true", "yes", "on"}:
            self.llm_extra_body = {"enable_thinking": True}
        elif raw_thinking in {"0", "false", "no", "off"}:
            self.llm_extra_body = {"enable_thinking": False}
        elif "qwen3" in str(self.model_name or "").lower():
            self.llm_extra_body = {"enable_thinking": False}

        # 和风天气数据源配置：只允许 db / api，统一小写归一化
        raw_weather_source = (os.getenv("weather_source", "db") or "db").strip().lower()
        if raw_weather_source not in ("db", "api"):
            raise ValueError(
                f"weather_source 配置非法：{raw_weather_source!r}，仅支持 db 或 api"
            )
        self.weather_source = raw_weather_source
        self.weather_api_key = os.getenv("weather_api_key", "")
        self.weather_api_host = os.getenv("weather_api_host")
        self.weather_timezone = os.getenv("weather_timezone", "Asia/Shanghai")
        self.weather_api_base_url = (
            f"https://{self.weather_api_host}".rstrip("/") if self.weather_api_host else None
        )
        self.weather_city_lookup_url = (
            f"{self.weather_api_base_url}/geo/v2/city/lookup" if self.weather_api_base_url else None
        )

        # 天气采集城市：包含演示种子数据涉及的四川城市，可按需增删
        self.weather_cities = {
            "guangzhou": {"name": "广州", "lat": "23.13", "lon": "113.26"},
            "beijing": {"name": "北京", "lat": "39.90", "lon": "116.41"},
            "shanghai": {"name": "上海", "lat": "31.23", "lon": "121.47"},
            "chengdu": {"name": "成都", "lat": "30.67", "lon": "104.06"},
            "dujiangyan": {"name": "都江堰", "lat": "30.99", "lon": "103.62"},
            "leshan": {"name": "乐山", "lat": "29.55", "lon": "103.77"},
            "deyang": {"name": "德阳", "lat": "31.13", "lon": "104.40"},
            "mianyang": {"name": "绵阳", "lat": "31.47", "lon": "104.68"},
        }

        # 入库数据的新鲜度阈值（分钟），0 表示按 weather_schedule_time 每天跑一次
        self.weather_interval_minutes = int(os.getenv("weather_interval_minutes", 0))
        self.weather_schedule_time = os.getenv("weather_schedule_time", "01:00")

        # Milvus向量数据库配置
        self.milvus_host = os.getenv("milvus_host", "127.0.0.1")
        self.milvus_port = int(os.getenv("milvus_port", 19530))
        self.tour_group_name = os.getenv("tour_group_name", "tour_group")

        # 嵌入模型配置
        self.embedding_base_url = (os.getenv("embedding_base_url") or "").rstrip("/")
        self.embedding_api_key = os.getenv("embedding_api_key", "")
        self.embedding_model = os.getenv("embedding_model", "")
        self.embedding_url = (
            f"{self.embedding_base_url}/embeddings" if self.embedding_base_url else None
        )
        try:
            self.embedding_dim = int(os.getenv("embedding_dim", "1024"))
        except ValueError as exc:
            raise ValueError("embedding_dim 必须是正整数") from exc
        if self.embedding_dim <= 0:
            raise ValueError("embedding_dim 必须是正整数")

        # MySQL数据库配置：不内置弱密码默认值，缺失凭据由 require_mysql 按组件校验
        self.db_host = os.getenv("mysql_host", "127.0.0.1")
        self.db_user = os.getenv("mysql_user", "root")
        self.db_password = os.getenv("mysql_password", "")
        self.db_port = int(os.getenv("mysql_port", 3306))
        self.db_name = os.getenv("mysql_db", "travel_rag")
        self.db_connect_timeout = int(os.getenv("mysql_connect_timeout", 10))
        self.db_pool_size = int(os.getenv("mysql_pool_size", 5))

    @staticmethod
    def _require_fields(fields: dict) -> None:
        """校验指定组件所需配置项，缺失时给出明确提示。"""
        missing = [name for name, value in fields.items() if not str(value or "").strip()]
        if missing:
            raise RuntimeError(f"缺少必填配置项：{', '.join(missing)}，请在 .env 中补齐")

    def require_llm(self) -> None:
        """校验大模型配置（主对话服务与 A2A 专家推理需要）。"""
        self._require_fields({
            "llm_base_url": self.base_url,
            "llm_api_key": self.api_key,
            "llm_model_name": self.model_name,
        })

    def require_embedding(self) -> None:
        """校验 Embedding 配置（旅游团 RAG 与向量初始化脚本需要）。"""
        self._require_fields({
            "embedding_base_url": self.embedding_base_url,
            "embedding_api_key": self.embedding_api_key,
            "embedding_model": self.embedding_model,
        })

    def require_mysql(self) -> None:
        """校验 MySQL 基础配置；密码允许为空（部分本地实例无密码）。"""
        self._require_fields({
            "mysql_host": self.db_host,
            "mysql_user": self.db_user,
            "mysql_db": self.db_name,
        })

    def get_mysql_config(self):
        """返回 MySQL数据库配置元组"""
        return self.db_host, self.db_user, self.db_password, self.db_name


if __name__ == "__main__":
    config = Config()
    # 仅打印脱敏信息，禁止在终端输出数据库密码
    password_state = "***" if config.db_password else "(empty)"
    print(
        f"mysql={config.db_host}:{config.db_port}/{config.db_name} "
        f"user={config.db_user} password={password_state}"
    )
    print(config.log_file)
