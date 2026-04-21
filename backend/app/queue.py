from redis import Redis
from rq import Queue

from app.settings import settings


def get_redis() -> Redis:
    return Redis.from_url(settings.redis_url)


def get_queue() -> Queue:
    return Queue(settings.rq_queue_name, connection=get_redis(), default_timeout=600)

