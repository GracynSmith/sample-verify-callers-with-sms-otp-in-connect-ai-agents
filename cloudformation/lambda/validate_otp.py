import os, hashlib, time, boto3

dynamodb = boto3.resource('dynamodb')
OTP_TABLE = os.environ['DYNAMODB_OTP_TABLE']

def lambda_handler(event, context):
    details = event.get('Details', {})
    params = details.get('Parameters', {})
    contact_id = details.get('ContactData', {}).get('ContactId') or params.get('contactId')
    input_code = params.get('inputCode')

    table = dynamodb.Table(OTP_TABLE)
    response = table.get_item(Key={'ContactId': contact_id})
    if 'Item' not in response:
        return {"status": "EXPIRED", "message": "Code expired or not requested."}

    item = response['Item']
    if int(time.time()) > item.get('ttl', 0):
        table.delete_item(Key={'ContactId': contact_id})
        return {"status": "EXPIRED", "message": "Verification code expired."}
    if item.get('attempts', 0) >= 3:
        table.delete_item(Key={'ContactId': contact_id})
        return {"status": "MAX_ATTEMPTS_EXCEEDED", "message": "Maximum attempts reached."}

    input_hash = hashlib.sha256(input_code.encode('utf-8')).hexdigest()
    if input_hash == item.get('otpHash'):
        table.delete_item(Key={'ContactId': contact_id})  # single-use
        return {"status": "VERIFIED", "message": "Identity verified successfully."}

    table.update_item(
        Key={'ContactId': contact_id},
        UpdateExpression="SET attempts = attempts + :val",
        ExpressionAttributeValues={':val': 1}
    )
    return {"status": "INVALID", "message": "Incorrect code. Please try again."}
