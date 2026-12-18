# Verify callers with SMS one-time passcodes in Amazon Connect AI agents (AWS Sample)

Self-service voice lines lose their value the moment a caller asks about their own account. Before an AI agent can share a claim status or a
policy detail, it has to know who is calling, and a knowledge check on its own (account number plus date of birth) is easy to get from a
letter or a data breach. A one-time passcode sent to the caller's phone adds the second factor, but SMS has usually meant provisioning a
number, waiting for carrier registration and writing a template that must be approved.

This sample puts both factors inside an Amazon Connect AI agent. The caller says their account number and date of birth, which are checked
against Amazon Connect Customer Profiles, and then keys in a six-digit code texted by **AWS End User Messaging Notify**. Notify sends from
AWS-managed numbers with pre-approved templates, so there is no number to provision, no carrier registration to wait for and no template to
write. The code is created, sent and checked inside AWS Lambda, so the AI agent never receives it from a tool and sees only the digits the
caller enters.

One AWS CloudFormation template deploys everything into an **existing** Amazon Connect instance, with no scripts to run. The sample is a custom
integration built from documented AWS building blocks. It is not a supported turnkey feature, so deploy it in a non-production account first.

The full instruction manual, with every step, screenshot, call transcript and lab, is in [`docs/MANUAL.md`](docs/MANUAL.md) (also as
[`docs/MANUAL.pdf`](docs/MANUAL.pdf)).

## What it does

A policyholder calls to check a claim. The AI agent works through three flow modules saved as tools, in a fixed order:

1. **Knowledge check (`VerifyCustomer`).** The AI agent asks for the account number and date of birth, reads both back once in one sentence,
   and calls the tool after the caller confirms. The tool looks up the profile by account number and compares the date of birth. On a match it
   saves the verified mobile number, profile ID and account number on the contact and returns only the caller's first name to the AI agent.
2. **Send the code (`GenerateAndSendOTP`).** The tool takes no input from the AI agent. It checks that the knowledge check passed on this call,
   reads the mobile number from the contact and invokes a Lambda function that creates a random six-digit code, stores only its SHA-256 hash in
   Amazon DynamoDB for five minutes keyed by the contact ID, and texts the code through Notify. The AI agent gets back only the last four digits
   of the mobile number.
3. **Check the code (`ValidateOTP`).** The caller keys in or says the code, and the AI agent passes those digits to the tool. A second Lambda
   function hashes them and compares the result with the stored hash. A match deletes the record, so each code works once, and only then does
   the tool return the policy and claim details.

When verification fails, the AI agent offers a retry or one new code and then transfers the caller to a team queue. It never shares account
data before `ValidateOTP` returns `VERIFIED`:

| What happens | What the tools return | What the caller hears |
|---|---|---|
| Wrong date of birth | `verification_failed` | One more try, then a transfer. No code is sent. |
| Wrong code | `INVALID` | A request to enter the code again |
| Code older than five minutes | `EXPIRED` | An offer of one new code, then a transfer |
| Three wrong codes | `MAX_ATTEMPTS_EXCEEDED` on the next entry | An offer of one new code, then a transfer |

The five-minute expiry and the three-attempt limit are enforced in the validate Lambda function, so the prompt cannot override them.

## Architecture

![Step 1: the call and the knowledge check](docs/images/architecture-step-1-knowledge-check.png)

The second diagram, the code sent and checked, and the third, how customer profiles get in, are in the manual
(`docs/images/architecture-step-2-code.png`, `docs/images/architecture-profiles-ingest.png`), with a note on every part.

## What a verified call sounds like

This transcript is from a real test call (the account number, date of birth, code and mobile digits are test values). The grey tags show where
each tool runs.

<img src="docs/images/transcript-lab1-verified-call.png" alt="Transcript of a verified test call" width="560">

## What gets deployed

One stack, `otp-verify-caller.yaml`, creates:

- **The conversation:** an Amazon Q in Connect AI agent with its prompt and five tools (`VerifyCustomer`, `GenerateAndSendOTP`, `ValidateOTP`,
  `Complete`, `Escalate`), its security profile, an Amazon Lex bot with the `AmazonQinConnect` intent and the Amazon Connect agentic voice speech
  model, and the inbound voice flow `OTP-Verify-Inbound-Voice`. It uses an existing Amazon Q in Connect assistant on the instance, or creates one.
- **The code:** two Lambda functions with separate least-privilege roles (the one that checks the code has no messaging permission) and a
  DynamoDB table that holds only a hash of each code, for a few minutes.
- **The customer data:** a Customer Profiles object type and sample profiles in your existing domain, and a Profile Drop path (an S3 bucket,
  a Lambda function, Amazon Kinesis Data Streams and Amazon EventBridge Pipes) that adds or updates a customer from a CSV, so you can add yourself.
- **One helper Lambda function** that runs only while the stack is created, updated or deleted. It discovers your Customer Profiles domain,
  queue, assistant and phone number, and creates what the stack cannot create with CloudFormation resource types alone.

## Prerequisites

- An existing Amazon Connect instance in the Region where you deploy. Use a non-production instance.
- Customer Profiles enabled on the instance, with a domain. The stack adds its own object type and sample profiles, and never creates,
  changes or deletes the domain itself.
- An AWS End User Messaging Notify configuration in the same Region, in **Active** status, that can send text messages to your country. Create it
  in the console first (a few minutes) and note its **Notify configuration ID**.
- A phone number claimed on the instance for the test call. A spare number is best, because while the stack exists callers to it reach the
  sample's AI agent.
- A standard queue for callers the AI agent transfers (default `BasicQueue`).
- A mobile phone that can receive text messages.
- Permission to create CloudFormation stacks with named IAM roles, Lambda functions, Amazon Lex bots and the other resources listed above.
- An Amazon S3 bucket in the same Region for the template.

## Deploy

Plan about 20 minutes for the deploy and 40 to 45 minutes from start to finish, labs included. In our test the stack itself took about
3 minutes to create. The full walkthrough, with screenshots, is the **Deploy** section of the [manual](docs/MANUAL.md#deploy).

1. **Create the Notify configuration** in the AWS End User Messaging console and wait until it is **Active**.
2. **Upload** `cloudformation/otp-verify-caller.yaml` to your S3 bucket and copy its Object URL. All Lambda code is inside the template, so
   there is nothing else to upload. Create the stack from your own bucket: a file uploaded from your computer is stored in a bucket
   CloudFormation creates in your account, and that bucket stays after you delete the stack.
3. **Create the stack** in the CloudFormation console from that URL:

   | Parameter (console label) | What to enter |
   |---|---|
   | Amazon Connect instance ID or ARN | **Required.** Your instance. Customer Profiles must already be enabled on it |
   | Notify configuration ID or ARN | **Required.** The ID from step 1, for example `notify-0123456789abcdef0123456789abcdef` |
   | Notify CODE_VERIFICATION template ID | Default `notify-code-verification-english-001`. Another pre-approved template changes the language of the text |
   | Escalation queue name | Default `BasicQueue` |
   | Flow voice, Flow voice engine | Defaults `KATIE` and `connect:agentic` |
   | Claimed phone number to point at the flow, E.164 | Optional. Blank leaves every number unchanged, and you assign one yourself in Lab 0.3 |
   | Deployment suffix | Blank for the first deployment in the Region. A short suffix such as `b2` for each later one |

   Acknowledge that the stack creates IAM resources with custom names, then choose **Submit**.
4. **Run the labs** in the manual: Lab 0 (check the outputs, add yourself with Profile Drop, assign the phone number, look at what the stack
   built), Lab 1 (a verified call) and Lab 2 (the failure paths).

## Add yourself as a test customer

The sample profiles have 555 numbers, so a code sent to them goes nowhere. In AWS CloudShell, upload `cloudformation/profile-drop.sh` and run
`chmod +x profile-drop.sh && ./profile-drop.sh`. It finds the stack and its drop bucket by itself, then asks for your first and last name, an account
number (press Enter to accept a suggested one and write it down), your date of birth (`MM-DD-YYYY`), your mobile number in E.164 and a postal code. Without CloudShell, fill in `cloudformation/data/profile-drop-template.csv` and upload it to that bucket. The
profile appears in Profile explorer within about 30 seconds.

## Before production

- **Transcripts.** The code the caller enters passes through the AI agent to `ValidateOTP` and, in testing, appeared in the call transcript as
  plain digits. Check that your transcript, recording and redaction settings handle the code and the date of birth the way your policies require.
- **Escalation.** The Escalate tool transfers to the queue you named. Staff that queue and set its hours for callers who fail verification.
- **Limits.** Change the expiry and the attempt limit in the validate Lambda function if your policy differs.
- **Language and formats.** The prompt is in English and dates are compared as `MM-DD-YYYY` text. Change both together, along with the Notify template.
- **Ownership.** This is a sample custom integration. Build, test and validate your own version.

## Troubleshooting

| Symptom | What to check |
|---|---|
| The AI agent reports a technical issue at the first tool | The security profile must be linked to the AI agent itself, not only a version (`Target entity not found`). The stack does this. To see the exact error, turn on the Amazon Q in Connect assistant's event logs and read the `tool_result` entry |
| Opening the bot under Conversational AI returns an access error | The bot needs the tag `AmazonConnectEnabled=True`. The stack sets it |
| The bot page shows "Amazon Connect AI agent is not supported for the Conversational AI bot created outside Connect console" | Expected for a bot created through the API. The stack sets the same intent and speech model the console would |
| `PhoneNumberUsed` shows `none (not changed)` | You left the phone number parameter blank. Assign the number to `OTP-Verify-Inbound-Voice` in Lab 0.3 |
| No text arrives | Check that your profile has your own mobile (Profile Drop), and that the Notify configuration is Active and can send to your country |
| A stack fails | Open the stack's Events tab, then the log group `/aws/lambda/otp-notify-helper` (plus `-<suffix>` if you set one) |

## Clean up

If you assigned the phone number to the flow yourself in Lab 0.3, point it back at another flow first, because the flow cannot be deleted while a
number uses it. Then delete the stack in the CloudFormation console. It deletes the resources it created, including the buckets (emptied first) and
the OTP table. It keeps your Connect instance, the Customer Profiles domain and its profiles, an Amazon Q in Connect assistant that existed before
the stack, the Notify configuration and the claimed phone number. A KMS key that the stack created is scheduled for deletion and is removed after
7 days.

## Repository layout

| Path | What it is |
|---|---|
| `cloudformation/otp-verify-caller.yaml` | The template you deploy. Generated, do not edit by hand |
| `cloudformation/otp-verify-caller.skeleton.yaml`, `cloudformation/build_template.py` | The template source and the generator that inlines the files below |
| `cloudformation/helper/` | The deploy-time helper Lambda function and its unit tests |
| `cloudformation/lambda/` | The generate, validate and Profile Drop Lambda functions |
| `cloudformation/profile-drop.sh`, `cloudformation/data/` | Profile Drop for CloudShell and its CSV template |
| `scripts/` | Source files the template is built from: the three flow modules, the AI agent prompt, the inbound flow and the sample profiles |
| `docs/` | The instruction manual (`MANUAL.md`, `MANUAL.pdf`) and its images |

## Build from source and tests

`py cloudformation/build_template.py` regenerates `otp-verify-caller.yaml` from the skeleton and the source files, and `--check` fails if the file on
disk differs. It needs Python 3 and PyYAML. Run the unit tests with `py -m unittest discover -s cloudformation/helper/tests`. Nothing in the build
or the tests calls AWS.

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
