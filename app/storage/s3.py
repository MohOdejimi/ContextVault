import boto3
from collections.abc import Generator 
from botocore.client import BaseClient

from app.core.config import S3_REGION_NAME

def create_s3_client() -> BaseClient:
    return boto3.client("s3", S3_REGION_NAME)


def get_s3_client() -> Generator[boto3.client, None, None]:
    s3_client = create_s3_client()
    yield s3_client
    s3_client.close()
