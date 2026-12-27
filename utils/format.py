"""MySQL 查询结果的 JSON 序列化工具。

default_encoder 用于转换单个值；DateEncoder 用于 json.dumps 的 cls 参数。
"""
import json
from datetime import date, datetime, timedelta
from decimal import Decimal


def default_encoder(obj):
    """转换单个数据库特殊类型；未识别类型抛出 TypeError，避免递归序列化溢出。"""
    if isinstance(obj, datetime):
        return obj.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(obj, date):
        return obj.strftime('%Y-%m-%d')
    if isinstance(obj, timedelta):
        return str(obj)
    if isinstance(obj, Decimal):
        return float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

class DateEncoder(json.JSONEncoder):
    """供 json.dumps(data, cls=DateEncoder) 使用的自定义编码器。"""

    def default(self, obj):
        if isinstance(obj, (datetime, date, timedelta, Decimal)):
            return default_encoder(obj)
        return super().default(obj)