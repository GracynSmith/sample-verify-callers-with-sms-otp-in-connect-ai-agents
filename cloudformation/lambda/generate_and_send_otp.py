import os, secrets, hashlib, time, boto3

dynamodb = boto3.resource('dynamodb')
notify = boto3.client('pinpoint-sms-voice-v2')

OTP_TABLE = os.environ['DYNAMODB_OTP_TABLE']
NOTIFY_CONFIG_ID = os.environ['NOTIFY_CONFIGURATION_ID']
NOTIFY_TEMPLATE_ID = os.environ['NOTIFY_TEMPLATE_ID']  # a CODE_VERIFICATION template

def lambda_handler(event, context):
    details = event.get('Details', {})
    params = details.get('Parameters', {})
    # ContactId comes from the contact data Connect injects - NOT from the LLM.
    contact_id = details.get('ContactData', {}).get('ContactId') or params.get('contactId')
    phone_number = params.get('phoneNumber')
    if not contact_id or not phone_number:
        return {"status": "FAILED", "message": "Missing required parameters."}

    otp_code = f"{secrets.randbelow(1_000_000):06d}"
    otp_hash = hashlib.sha256(otp_code.encode('utf-8')).hexdigest()
    ttl_epoch = int(time.time()) + 300  # 5-minute TTL

    dynamodb.Table(OTP_TABLE).put_item(Item={
        'ContactId': contact_id,
        'phoneNumber': phone_number,
        'otpHash': otp_hash,
        'ttl': ttl_epoch,
        'attempts': 0
    })

    try:
        kwargs = {
            "NotifyConfigurationId": NOTIFY_CONFIG_ID,
            "DestinationPhoneNumber": phone_number,
            "TemplateVariables": {"code": otp_code},  # values are strings
        }
        if NOTIFY_TEMPLATE_ID and NOTIFY_TEMPLATE_ID != "UNSET_DEFAULT_TEMPLATE":
            kwargs["TemplateId"] = NOTIFY_TEMPLATE_ID
        notify.send_notify_text_message(**kwargs)
        masked = phone_number[:2] + "*****" + phone_number[-4:]
        return {"status": "SUCCESS", "maskedPhoneNumber": masked,
                "message": f"Security code dispatched to number ending in {phone_number[-4:]}."}
    except Exception as e:
        return {"status": "FAILED", "message": str(e)}
