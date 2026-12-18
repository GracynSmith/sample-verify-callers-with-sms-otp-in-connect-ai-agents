# Profile Drop: each CSV row becomes one JSON record on the Kinesis stream.
# Logs only row counts and account numbers, never PII.
import csv, io, json, os, urllib.parse
import boto3

s3 = boto3.client("s3")
kinesis = boto3.client("kinesis")
STREAM = os.environ["STREAM_NAME"]

def lambda_handler(event, context):
    total = 0
    for rec in event.get("Records", []):
        bucket = rec["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8-sig")
        for row in csv.DictReader(io.StringIO(body)):
            row = {k.strip(): v.strip() for k, v in row.items() if k and v and v.strip()}
            acct = row.get("AccountNumber")
            if not acct:
                continue
            kinesis.put_record(StreamName=STREAM, Data=json.dumps(row), PartitionKey=acct)
            total += 1
            print(f"queued account {acct}")
    print(f"processed {total} rows")
    return {"rows": total}
