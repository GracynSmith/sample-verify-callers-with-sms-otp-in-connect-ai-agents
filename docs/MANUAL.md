# Verify callers with SMS one-time passcodes in Amazon Connect AI agents

A self-service AI agent checks who is calling with two factors before it shares any account detail: something the caller knows (account number and date of birth, checked against Amazon Connect Customer Profiles) and something the caller has (a six-digit code texted by AWS End User Messaging Notify). The code is created, sent and checked inside AWS Lambda, so the AI agent sees only the digits the caller enters.

Version 1.0 | Updated 2026-12-18 | Owner: Gracyn Smith (grxsmith) | Status: Published | License: MIT-0 (sample code)

## Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Deploy](#deploy)
- [Lab 0 - Verify & Configure](#lab-0)
- [Lab 1 - Verify a caller](#lab-1)
- [Lab 2 - When verification fails](#lab-2)
- [FAQ](#faq)
- [Resources](#resources)

<a id="overview"></a>

## Overview

### What this is

A self-service AI agent in Amazon Connect that verifies a caller before it shares any account detail. It uses two factors: something the caller **knows** (their account number and date of birth, checked against Amazon Connect Customer Profiles) and something the caller **has** (their registered mobile, proven with a six-digit code sent through AWS End User Messaging Notify).[[1]](#ref-1) The code is generated, sent and checked inside AWS Lambda functions, so the AI agent never receives it from a tool and sees only the digits the caller enters.

### A day in the life

- **1. The call.** A policyholder calls to check a claim. The AI agent asks for the account number and date of birth, then reads both back once to confirm.
- **2. Knowledge check.** The AI agent's **VerifyCustomer** tool looks up the profile by account number and compares the date of birth. The mobile number stays on the contact and is never given to the AI agent.
- **3. The code.** **GenerateAndSendOTP** texts a six-digit code to the mobile on file. The caller hears only the last four digits of the number.
- **4. Verified.** The caller keys in the code. **ValidateOTP** checks it and only then returns the claim status, which the AI agent reads back.

![The three steps, each run by a flow module tool of the self-service AI agent](images/VerifyAndAuthenticateCustomer.png)

*The three steps, each run by a flow module tool of the self-service AI agent*

1. **Step 1, Verify Customer.** The customer reaches the self-service orchestration AI agent. Flow Module as a Tool 1 runs Get Profile and returns the results, and the customer is identified.
2. **Step 2, Send Notify Text Message.** Flow Module as a Tool 2 calls the API that creates a six-digit code, stores its SHA-256 hash in DynamoDB with a five-minute time to live, and texts the code to the customer's phone by SMS.
3. **Step 3, Authenticate Customer.** The customer gives the code back. Flow Module as a Tool 3 calls the API that validates it against DynamoDB, and the customer is authenticated.

### Where it fits

Any self-service voice line that must confirm identity before it discloses account data or makes a change: insurance claims, banking, utilities and public services. It drops into an Amazon Connect AI agent that you invoke from a contact flow, and the three tools are ordinary flow modules that other flows can reuse.[[6]](#ref-6)[[7]](#ref-7)

### What challenges it solves

- **Weak knowledge questions.** Static answers such as a date of birth can be found in breached data. A code sent to the registered mobile proves possession of the phone.
- **Slow SMS setup.** Notify uses AWS-managed numbers and pre-approved templates, so there is no number to provision, no carrier registration to wait for and no template to write.[[1]](#ref-1)[[3]](#ref-3)
- **Secrets near the model.** The AI agent never receives the code or the full phone number. It gets only a status and a masked number, so it cannot leak what it never had.
- **The code sent to the wrong phone.** The number is read from the verified profile on the contact, not from anything the caller says, so the agent cannot be talked into texting another number.

### What will be deployed

One CloudFormation stack into your existing Amazon Connect instance creates:

- A Customer Profiles object type for the sample customers, with two data sources: an S3 import that loads five sample customers, and a **Profile Drop** path that adds or updates a customer from a CSV in seconds.
- Two Lambda functions with separate least-privilege roles: one generates and sends the code, the other checks it and has no messaging permission. A DynamoDB table holds only a hash of each code, for a few minutes.
- Three flow modules saved as AI agent tools: **VerifyCustomer**, **GenerateAndSendOTP** and **ValidateOTP**.
- An Amazon Q in Connect AI prompt and AI agent with those tools, and the security profile that allows the agent to run them.
- An Amazon Lex bot with the AI agent intent, an inbound voice flow, and optionally your claimed phone number pointed at that flow.[[8]](#ref-8)

You create the Notify configuration yourself first, because it takes only a few minutes in the console. See [Deploy](#deploy).

### How long it takes

| Part | Time | What you do |
|---|---|---|
| [Deploy](#deploy) | About 20 minutes | Create the S3 bucket, upload the template, enter the stack parameters in CloudFormation and create the stack. The stack itself took about 3 minutes in our test. |
| [Lab 0 - Verify & Configure](#lab-0) | About 10 minutes | Check the outputs, add yourself with Profile Drop, point your phone number at the flow if needed, and look at what the stack built. |
| [Lab 1](#lab-1) and [Lab 2](#lab-2) | 10 to 15 minutes | Make the test calls. |
| **Total** | **40 to 45 minutes** | Conservative estimates. Add a few minutes if you still need to create the Notify configuration. |

---

<a id="architecture"></a>

## Architecture

> **What this section shows** How one call is verified with two factors, and how the customer profiles it checks against get into Amazon Connect. Read each diagram from top to bottom. Every box shows the official AWS service icon and has a note beside it. The note starts with a one-line definition of the service in plain words, then says what that piece does in this design.

The solution is serverless. **Amazon Connect** owns the call: an inbound flow hands the caller to an **AI agent** through an **Amazon Lex** bot, and the AI agent works through three **flow modules saved as tools**. Two small **AWS Lambda** functions handle the code: one creates and sends it through **AWS End User Messaging Notify**, the other checks it. An **Amazon DynamoDB** table holds only a hash of each code, for five minutes. The first diagram is the knowledge check, the second is the code, and the third shows how customer profiles are loaded.

### Step 1: the call and the knowledge check

![Architecture diagram](images/architecture-step-1-knowledge-check.png)

**What each part does**

- **The caller's phone: any phone that can call and receive text messages.** The caller asks about a claim and gives an account number and date of birth.
- **Amazon Connect flow: the steps a contact follows.** Sets the voice and recording with redacted analytics, starts an Amazon Q in Connect session, and passes the caller to the bot with a 15-second wait for speech.
- **Amazon Lex: AWS's service for voice and text conversations.** The bot carries a single AI agent intent, which hands every turn of the conversation to the AI agent.[[8]](#ref-8)
- **AI agent: a generative AI agent in Amazon Connect that follows a prompt and calls tools.** The prompt requires the three verification steps in order and allows account details only after the code is verified.[[7]](#ref-7)
- **Its five tools.** The three flow modules below, plus Complete (end the call) and Escalate (transfer to a person). A security profile allows the agent to run the modules.[[10]](#ref-10)
- **Flow module saved as a tool: reusable flow logic that an AI agent can call.** VerifyCustomer looks up the profile by account number and compares the date of birth. No Lambda function.[[6]](#ref-6)
- **Amazon Connect Customer Profiles: the customer database inside Amazon Connect.** Holds each customer's account number, date of birth, registered mobile and policy details.[[5]](#ref-5)
- **Contact attributes: values saved on the call itself.** On a match the module saves the verified mobile, profile ID and account number here. It returns only the caller's first name to the AI agent.
- **An Amazon Connect queue where a person answers.** The AI agent escalates after two failed knowledge checks, a code that cannot be sent, or repeated wrong codes.

*Reading the diagram. Blue blocks and thick arrows are the knowledge check (steps 1 to 5). Dotted arrows are a lookup and the escalation path.*

### Step 2: the code, sent and checked

![Architecture diagram](images/architecture-step-2-code.png)

**What each part does**

- **The same AI agent, after a successful knowledge check.** It calls the next tool with no input. It never holds the phone number or the generated code.
- **Flow module saved as a tool.** GenerateAndSendOTP runs only if VerifyCustomer marked this call verified, and reads the mobile from the contact attributes, so the agent cannot be talked into texting another number.[[6]](#ref-6)
- **AWS Lambda: code that runs on demand, with no servers to manage.** Creates a random six-digit code and sends it. Its role can write the hash and send through Notify, nothing else.[[12]](#ref-12)
- **Amazon DynamoDB: a serverless key-value database.** One item per call, keyed by the contact ID: the SHA-256 hash of the code, an attempt count and a five-minute expiry. The raw code is never stored.[[15]](#ref-15)
- **AWS End User Messaging Notify: sends one-time codes from AWS-managed numbers with pre-approved templates.** No number to provision, no carrier registration and no template to write.[[1]](#ref-1)[[3]](#ref-3)
- **The caller's registered mobile.** The text proves the caller has the phone on file. The AI agent says only the last four digits of the number.
- **The AI agent waits for the code.** The flow allows a long pause while the caller opens the text, and the prompt says one short line if the caller is quiet.
- **Flow module saved as a tool.** ValidateOTP passes the digits to the validate function, then, only on VERIFIED, looks up the profile again and returns the policy and claim details.
- **AWS Lambda: the second function.** Hashes the entry and compares it, enforces the expiry and the attempt cap, and deletes the item on a match so the code works once. Its role has no messaging permission.
- **The same DynamoDB table.** The validate function reads, updates and deletes the item for this call. Expiry is checked in code because DynamoDB removes expired items only eventually.[[15]](#ref-15)
- **Amazon Connect Customer Profiles.** The account details reach the AI agent here, after the caller is verified, and not earlier.[[5]](#ref-5)

*Reading the diagram. Orange blocks are the code path: the two tools and their two Lambda functions (steps 6 to 12). White blocks are shared services. Both functions key the item on the contact ID that Amazon Connect passes to every flow-invoked Lambda function, not on a value the AI agent supplies.*

### Customer profiles: how they get in

![Architecture diagram](images/architecture-profiles-ingest.png)

**What each part does**

- **Amazon S3: AWS's object storage.** Holds the CSV with the five sample customers, whose mobiles are fictional 555 numbers.
- **Amazon AppFlow: moves data between services on a schedule.** A Customer Profiles S3 integration imports the CSV every 15 minutes; the stack starts the first run right away.[[13]](#ref-13)
- **Amazon S3: a second bucket for Profile Drop.** Any CSV with the same header, from the script or the console, starts the real-time path.
- **AWS Lambda: code that runs on demand.** Reads the uploaded CSV and puts each row on the stream as one record.
- **Amazon Kinesis Data Streams: a real-time data stream.** Carries the profile records in order.[[16]](#ref-16)
- **Amazon EventBridge Pipes: connects a source to a target with no code.** Reads the stream and forwards each record to the event bus.[[14]](#ref-14)
- **Amazon EventBridge event bus: routes events between services.** An event integration delivers the records to Customer Profiles, usually within 30 seconds.
- **Amazon Connect Customer Profiles.** Both paths feed the same object type, which maps each CSV column to a profile field and keys the profile on the account number. A second drop with the same account number updates the profile.

*Reading the diagram. Blue blocks are the batch import that loads the samples. Orange blocks are Profile Drop, the real-time path you use in Lab 0 to add yourself.*

### Why this design

- **The generated code stays out of the model.** The code is created, hashed, sent and checked inside the two Lambda functions. The AI agent receives a status and a masked number only, and sees the code only as the digits the caller enters.
- **The phone number stays out of the model.** VerifyCustomer saves the verified mobile on the contact. GenerateAndSendOTP takes no input, reads the number from the contact, and refuses to send unless VerifyCustomer succeeded on this call.
- **Two roles, two blast radii.** The generate function can write the hash and send through Notify. The validate function can read, update and delete the hash and has no messaging permission, so it can never send a message or create cost.
- **Correlation the model cannot set.** Both functions key the code on the contact ID from the Lambda event that Amazon Connect builds, not on a value the AI agent supplies.[[12]](#ref-12)
- **Reusable tools.** Each step is an ordinary flow module saved as a tool, so other flows and AI agents can use the same logic.[[6]](#ref-6)

## How it works

### One AI agent, five tools

The AI agent's prompt lists the order: knowledge check, send the code, check the code. Each flow module tool has its own instruction, and the AI agent receives each tool's result as structured data, for example `verificationStatus` or `otp_status`. It decides what to say from those values. Complete and Escalate end the AI agent's part of the call, and the flow either says goodbye or transfers the caller to the escalation queue.[[7]](#ref-7)

### Why the security profile matters

An AI agent can run a flow module only if its security profile lists that module under **Flow modules** and also has the permission to run flow modules. The stack creates a security profile with both and links it to the AI agent.[[10]](#ref-10)

### What runs at deploy time only

One helper Lambda function runs while the stack is created, updated or deleted. It discovers the Customer Profiles domain, queue, assistant and phone number first, then creates what CloudFormation has no resource type for: the flow modules as tools (through the CreateContactFlowModule API[[9]](#ref-9)), the AI prompt and agent, the Lex bot, the inbound flow and the phone number change. On delete it reverses those steps, including putting the phone number back on its previous flow. An AWS KMS key encrypts the AppFlow import when the Customer Profiles domain has no key of its own.

---

<a id="deploy"></a>

## Deploy

> **Build files** The deployment files are in the `cloudformation/` folder of this repository: the CloudFormation template `otp-verify-caller.yaml`, the Profile Drop script `profile-drop.sh` and its CSV template `data/profile-drop-template.csv` (used in Lab 0). All Lambda code is inside the template, so there is nothing else to upload.
> *Sample code license: MIT-0.*

You deploy the solution with AWS CloudFormation from the console, with no scripts or command line needed.[[11]](#ref-11) First you confirm the prerequisites and create the Notify configuration that sends the code. Then you upload the template to an Amazon S3 bucket in your account and create one stack in your existing Amazon Connect instance. In our test the stack took about 3 minutes to create.

### Here is what you will do in this section, start to finish:

1. Check the prerequisites and create the Notify configuration.
2. Upload the template to an S3 bucket.
3. Create the stack from the CloudFormation console.
4. Read the stack outputs you need for the labs.

### Step 1. Prerequisites

| You need | Details |
|---|---|
| **An Amazon Connect instance** | An existing instance in the AWS Region where you deploy. Note its **instance ARN** (Amazon Connect console, choose the instance; the ARN ends in the instance ID). Use a non-production instance. |
| **Customer Profiles enabled** | Customer Profiles enabled on the instance with a domain.[[5]](#ref-5) The stack adds its own object type and sample profiles to that domain. It never creates, changes or deletes the domain itself. |
| **A Notify configuration** | An AWS End User Messaging Notify configuration in the same Region, in **Active** status, that can send text messages to your country.[[1]](#ref-1)[[2]](#ref-2) You create it in Step 1.1. Note its **Notify configuration ID**. |
| **A claimed phone number** | A phone number claimed on the instance for the test call. A spare number is best: while the stack exists, callers to it reach the sample's AI agent. The stack puts back the number's previous flow when you delete it. |
| **An escalation queue** | A standard queue for callers the AI agent transfers to a person. The default is `BasicQueue`, which every new instance has. |
| **A mobile phone** | A phone that can receive text messages. You call from it, and the code is texted to it. |
| **AWS permissions** | Permission to create CloudFormation stacks with named IAM roles, Lambda functions, Amazon Lex bots and the other resources in the [Architecture](#architecture) section, for example an administrator role in a sandbox account. |

#### 1.1 Create the Notify configuration

Notify sends the code from AWS-managed numbers with pre-approved templates, so there is no phone number to provision and no carrier registration to wait for.[[1]](#ref-1) Creating the configuration takes a few minutes in the console.

1. Open the AWS End User Messaging console in the same Region as your Connect instance.
2. Create a Notify configuration for code verification with the text message (SMS) channel and the countries your callers use.[[2]](#ref-2)
3. Wait until its status is **Active** under **Notify** &gt; **Notify configurations**. Choose its display name to open it and copy its **Notify configuration ID**. You enter it in Step 3.2 (the ARN also works).

![Image 1a: Notify configurations: the configuration in Active status](images/EUM-NotifyConfiguration-annotated.png)

*Image 1a: Notify configurations: the configuration in Active status*

![Image 1b: The configuration's details: Notify configuration ID and ARN](images/EUM-Notify-configurationID-redacted.png)

*Image 1b: The configuration's details: Notify configuration ID and ARN*

- **1a.** Red boxes mark **Notify configurations** in the navigation pane, the display name `ConnectOTPdemo` (choose it to open the configuration and copy its ARN) and the status **Active**. The page lists one configuration, with use case `CODE_VERIFICATION`, tier **Basic**, status **Active** and 30 supported countries. The **Notify spend limit** panel above it shows the account's monthly limit for Notify and the spend so far; when the set limit is reached, Notify rejects messages until the next billing cycle or until the limit is raised.
- **1b.** The **ConnectOTPdemo** details page: **Notify configuration ID** `notify-...` with a copy button, the **Notify configuration ARN** (the account ID is blurred), use case `CODE_VERIFICATION`, tier **Basic**, enabled channel **SMS** and status **Active**.

> **Which template sends the code** The stack uses the pre-approved English template `notify-code-verification-english-001` by default. Notify offers templates in many languages; you can pick another one in Step 3.2. You choose from the available templates and cannot edit them.[[3]](#ref-3)

### Step 2. Upload the template

1. Use `cloudformation/otp-verify-caller.yaml` from this repository.
2. In the Amazon S3 console, in the same Region as your Connect instance, choose **Create bucket** (or use a bucket you own). Keep **General purpose**, enter a name such as `otp-verify-artifacts-<account-id>-<region>` to keep it unique, leave **Block all public access** turned on, and choose **Create bucket**.
3. Upload `otp-verify-caller.yaml` to the top level of the bucket.

![Image 2a: Create bucket: General purpose and the bucket name](images/S3-CreateBucket-redacted.png)

*Image 2a: Create bucket: General purpose and the bucket name*

![Image 2b: The template at the top level of the bucket](images/S3-FilesUploaded-redacted.png)

*Image 2b: The template at the top level of the bucket*

- **2a.** The **Create bucket** page in US West (Oregon) us-west-2: bucket type **General purpose**, **Global namespace**, and the bucket name `otp-verify-artifacts-<account-id>-us-west-2` (the account ID is blurred).
- **2b.** The bucket's **Objects (1)** tab with `otp-verify-caller.yaml` (type yaml, about 173 KB) at the top level. The bucket name in the title has the account ID blurred.

4. Choose the file and copy its **Object URL**. It has this form:

   **Object URL**

   ```
   https://<bucket>.s3.<region>.amazonaws.com/otp-verify-caller.yaml
   ```

> **Why from S3** When you upload a template file from your computer instead, CloudFormation stores it in a bucket it creates in your account, and that bucket stays after you delete the stack. Creating the stack from your own bucket keeps the file in one place you control.[[11]](#ref-11)

### Step 3. Create the stack

#### 3.1 Create stack

1. In the CloudFormation console, in the same Region, choose **Create stack** &gt; **With new resources (standard)**.
2. Choose **Choose an existing template** &gt; **Amazon S3 URL**, paste the Object URL from Step 2, and choose **Next**.

![Image 3.1: Create stack: template from an Amazon S3 URL](images/CloudFormation-CreateStack-Step1-redacted.png)

*Image 3.1: Create stack: template from an Amazon S3 URL*

- **3.1.** **Choose an existing template** and **Amazon S3 URL** are selected, and the **Amazon S3 URL** box holds the Object URL of `otp-verify-caller.yaml` (the account ID is blurred). The console repeats the URL on the **S3 URL** line before you choose **Next**.

> **Replacing the template** If you upload a new version of the template while a Create stack page is open, start a fresh Create stack. The open page still holds the old parameters and fails when you submit.

#### 3.2 Specify stack details

Enter a stack name, for example `otp-verify-caller`, and the parameters below, group by group. Values marked *default* can stay as they are.

![Image 3.2: Specify stack details: stack name and every parameter group](images/CloudFormation-CreateStack-Step2-redacted.png)

*Image 3.2: Specify stack details: stack name and every parameter group*

- **3.2.** Stack name `otp-verify-caller`; the instance ARN (account ID blurred); the Notify configuration ID; the defaults `notify-code-verification-english-001`, `BasicQueue`, `KATIE` and `connect:agentic`; the claimed phone number (blurred); and a blank Deployment suffix.

| Parameter (as the console shows it) | What to enter |
|---|---|
| **Required: your Amazon Connect instance and Notify configuration** |  |
| Amazon Connect instance ID or ARN (required, used for the test call) | **Required.** Your instance ARN or ID. Customer Profiles must already be enabled on it. |
| Notify configuration ID or ARN (required, sends the code by text message) | **Required.** The Notify configuration ID from Step 1.1, for example `notify-0123456789abcdef0123456789abcdef`. The ARN also works. |
| **Defaults that match the tested scripts (change only if your account differs)** |  |
| Notify CODE_VERIFICATION template ID | *default* `notify-code-verification-english-001` |
| Escalation queue name (callers who fail verification go here) | *default* `BasicQueue`. The name of an existing standard queue. |
| Flow voice (matters for the test call) | *default* `KATIE` |
| Flow voice engine (matters for the test call) | *default* `connect:agentic` |
| **Optional: claimed phone number for the test call (leave blank to change no number)** |  |
| Claimed phone number to point at the flow, E.164 (matters for the test call) | Your claimed number in E.164, for example `+18005550100`. The stack points it at the sample flow and puts back its previous flow when you delete the stack. Leave it blank to change no number and point one at the flow `OTP-Verify-Inbound-Voice` yourself. |
| **Second copy in the same Region (leave blank for the first deployment)** |  |
| Deployment suffix (blank for the first deployment) | Blank for the first deployment in this Region. For each later deployment in the same account and Region, a short unique suffix such as `b2`, so resource names do not collide. **If you built this sample before in this account and Region, including with the scripts,** delete the leftover `/aws/lambda/otp-notify-*` log groups in CloudWatch first, or enter a suffix. Otherwise the stack stops before it starts with *Validation failed* and a name conflict on those log groups. |

#### 3.3 Configure stack options

Leave the options at their defaults. Under **Capabilities**, select the acknowledgment that AWS CloudFormation might create IAM resources with custom names, and choose **Next**.

![Image 3.3a: Configure stack options: no tags needed](images/CloudFormation-CreateStack-Step3a.png)

*Image 3.3a: Configure stack options: no tags needed*

![Image 3.3b: Capabilities: the IAM acknowledgment](images/CloudFormation-CreateStack-Step3b.png)

*Image 3.3b: Capabilities: the IAM acknowledgment*

- **3.3a.** **Tags - optional**: no tags are needed. Leave the other options at their defaults.
- **3.3b.** **Capabilities**: the template creates `AWS::IAM::Role` resources with custom names. The box **I acknowledge that AWS CloudFormation might create IAM resources with custom names** is selected.

#### 3.4 Review and create

Check the parameters and choose **Submit**.

![Image 3.4a: Review and create: the template is ready](images/CloudFormation-CreateStack-Step4a.png)

*Image 3.4a: Review and create: the template is ready*

![Image 3.4b: The bottom of the page with Submit](images/CloudFormation-CreateStack-Step4b.png)

*Image 3.4b: The bottom of the page with Submit*

- **3.4a.** **Step 1: Specify template** shows **Template is ready**. Scroll down to check the parameters you entered.
- **3.4b.** At the bottom of the page, choose **Submit**. You do not need **Create change set** or the quick-create link.

#### 3.5 Watch the deployment

The **Events** tab shows progress. The stack first runs a discovery step that checks your instance, Customer Profiles domain, queue, phone number and Notify configuration. If a value is missing or wrong, it stops within about a minute with a message that names the problem. The stack then waits for the first import of the sample customer profiles and builds the Amazon Lex bot, which takes about a minute. In our test the stack reached `CREATE_COMPLETE` in about 3 minutes, in a Customer Profiles domain that already held the sample profiles. In a new domain, the first import can add a few minutes.

![Image 3.5a: CREATE_IN_PROGRESS](images/CloudFormation-CreateStack-CreateInProgress-redacted.png)

*Image 3.5a: CREATE_IN_PROGRESS*

![Image 3.5b: CREATE_COMPLETE](images/CloudFormation-CreateStack-CreateComplete-redacted.png)

*Image 3.5b: CREATE_COMPLETE*

#### 3.6 Stack outputs

Open the **Outputs** tab. Lab 0 uses these values.

![Image 3.6: Stack outputs](images/CloudFormation-CreateStack-Outputs-redacted.png)

*Image 3.6: Stack outputs*

| Output | What it tells you |
|---|---|
| PhoneNumberUsed | The number to call in the labs. It shows `none (not changed)` if you left the phone number parameter blank. You then assign a number yourself in Lab 0.3. |
| DropBucketName, ProfileDropHint | Where Profile Drop puts a CSV to add or change a customer. Lab 0 uses it to add you. |
| ProfilesDomain | The Customer Profiles domain of your instance. |
| AIAgentArn, AssistantArn | The AI agent that runs the conversation, and the Amazon Q in Connect assistant it belongs to. |
| InboundFlowId, LexBotAliasArn | The inbound voice flow and the Amazon Lex bot alias it uses. |
| VerifyCustomerModuleId, GenerateAndSendOtpModuleId, ValidateOtpModuleId | The three flow modules that the AI agent uses as tools. |
| OtpTableName | The DynamoDB table that holds only a hash of each code, for a few minutes. |
| ImportBucketName, InstanceArn | The bucket with the sample customer CSV, and your instance. |

### Clean up

If you assigned the phone number yourself in Lab 0.3, point it back at its previous flow first.

When you are done, delete the stack in the CloudFormation console. Deleting it points the phone number back at its previous flow, removes the AI agent's security profile links and then the AI agent, and deletes the other resources the stack created, including the buckets (emptied first) and the OTP table.

Deleting the stack keeps your Connect instance, the Customer Profiles domain and the profiles in it, an Amazon Q in Connect assistant that existed before the stack, the Notify configuration and the claimed phone number. A KMS key that the stack created is scheduled for deletion and is removed after 7 days.

---

<a id="lab-0"></a>

## Lab 0 - Verify & Configure

Before the first call, confirm what the stack built and add yourself as a test customer, so the code is texted to your own phone.

### Here is what you will do in this section, start to finish:

1. Confirm the stack outputs.
2. Add yourself with Profile Drop and find your profile in Profile explorer.
3. Point your phone number at the inbound flow, if you left the phone number parameter blank.
4. Find the flow, the bot, the AI agent, its security profile and its three flow module tools in Amazon Connect.

### 0.1 Confirm the outputs

On the stack's **Outputs** tab, note **PhoneNumberUsed** (the number you call in Lab 1) and **DropBucketName** (used in 0.2). If **PhoneNumberUsed** shows `none (not changed)`, you also do 0.3.

### 0.2 Add yourself with Profile Drop

The stack loaded five sample customers with fictional 555 mobile numbers, so a code sent to them goes nowhere. Profile Drop creates a profile with your own mobile number, so the code reaches your phone. Running it again with the same account number updates that profile.

1. Open AWS CloudShell in the same Region and upload `profile-drop.sh` from the build files.
2. Run it. It finds the stack and its drop bucket by itself.

   **CloudShell**

   ```bash
   chmod +x profile-drop.sh && ./profile-drop.sh
   ```
3. Enter your first and last name. Press **Enter** to accept the suggested account number and **write it down**.
4. Enter a date of birth in `MM-DD-YYYY` format and your mobile number in E.164 format, for example `+12065550123`. Press **Enter** for the postal code.

> **You should see** `Profile CREATED` within about 30 seconds (`Profile UPDATED` if the account number already existed), followed by your name, your account number, your date of birth and your mobile number with all but the last four digits masked.

![Profile Drop in CloudShell](images/CloudShell-profile-drop-redacted.png)

*Profile Drop in CloudShell*

> **Without CloudShell** Fill in `profile-drop-template.csv` from the build files (keep the header, `BirthDate` in `MM-DD-YYYY`, `PhoneNumber` in E.164) and upload it to the drop bucket from the S3 console.

#### Find your profile in Profile explorer

1. Open **Profile explorer** in the Amazon Connect admin website. The **Customers** list shows your profile and the sample customers, for example Alice Johnson with date of birth `03-12-1984`.
2. Choose your name to see your profile, with the account number, date of birth and mobile number you entered.

![Customers in Profile explorer](images/ProfileExplorer-redacted.png)

*Customers in Profile explorer*

> **Profiles without a name** After you have made calls to the instance, the list also shows profiles with only a phone number. Amazon Connect creates them for callers it does not recognize. VerifyCustomer ignores them because it looks customers up by account number.

### 0.3 Point your phone number at the inbound flow (only if you left it blank)

The stack did not touch a phone number, so you assign one to the inbound flow yourself. Use a number already claimed on the instance.

1. In the Amazon Connect admin website, go to **Channels** &gt; **Phone numbers** and choose your number.
2. For **Contact flow/IVR**, choose `OTP-Verify-Inbound-Voice`, then choose **Save**.

> **You should see** `OTP-Verify-Inbound-Voice` in the **Contact flow/IVR** column for your number.

![The phone number pointed at the inbound flow](images/ClaimAnumber-ContactFlow-assigned-redacted.png)

*The phone number pointed at the inbound flow*

> **Before you delete the stack** Point the number back at its previous flow, or at another flow. The stack only restores a number that it changed itself.

### 0.4 Discover what the stack built in Amazon Connect

Sign in to the Amazon Connect admin website for your instance as an administrator. The pieces work as a chain: the **contact flow** answers the call and hands it to the **bot**, the bot passes the conversation to the **AI agent**, the **security profile** lets the AI agent run its tools, and the **flow module tools** do the verification.

#### 1a. Contact flow

Go to **Routing** &gt; **Flows** and open `OTP-Verify-Inbound-Voice`. It turns on flow logs, sets the voice, language, recording and redacted analytics, starts an Amazon Q in Connect session, and hands the caller to the AI agent through the bot. When the AI agent ends, the flow checks which tool ended it: `Complete` says goodbye, and `Escalate` transfers the caller to the working queue.

![Image 1a: The inbound contact flow](images/ContactFlow-OTP-Verify-Inbound-Voice.png)

*Image 1a: The inbound contact flow*

#### 1b. Conversational AI bot

Go to **Routing** &gt; **Flows** &gt; **Conversational AI** and open the bot whose name starts with `otp-notify-otp-verify-bot`. The name ends with a short ID that is new for each stack.

The bot connects the contact flow to the AI agent. In the flow, the **AI agent - verify caller** block (a **Get customer input** block) uses the bot's `live` alias. That block tells the bot which AI agent to use, through the session attribute `x-amz-lex:q-in-connect:ai-agent-arn`, and how long to wait for the caller to speak or key in digits. The bot has one intent, `AmazonQinConnect`, built on `AMAZON.QInConnectIntent`, which sends every caller turn to the AI agent in the Q in Connect session that the flow started. When the AI agent finishes, the bot returns control to the flow with the name of the tool that ended the conversation, which the flow reads as `$.Lex.SessionAttributes.Tool`.

![Image 1b: The bot's Configuration tab: the AmazonQinConnect intent and the Amazon Connect agentic voice speech model](images/ConversationalAI-Bot-redacted.png)

*Image 1b: The bot's Configuration tab: the AmazonQinConnect intent and the Amazon Connect agentic voice speech model*

> **Bot created outside the Connect console** The stack creates the bot through the Amazon Lex V2 API, so the console shows a notice that Amazon Connect AI agent is not supported for a bot created outside the Connect console. You can ignore it. The stack sets the same values the console would: the `AmazonQinConnect` intent and the **Amazon Connect agentic voice** speech model.

> **Optional: use a bot built in the Connect console** If you prefer a bot that the console fully supports, create your own and point the flow at it. In **Routing** &gt; **Flows** &gt; **Conversational AI**, create a bot, turn on **Amazon Connect AI agent intent** and choose this stack's Q in Connect domain, set **Speech model** to **Amazon Connect agentic voice**, then build the language and create a version and an alias. In the `OTP-Verify-Inbound-Voice` flow, open the **AI agent - verify caller** block, select your bot and alias, keep the other settings, and publish the flow. The stack does not manage this bot, so delete it yourself when you clean up.

#### 2a. AI agent

Go to **AI agent designer** &gt; **AI agents** and open `otp-notify-otp-verify-agent`.

This is the AI agent that the bot hands each caller turn to. Its prompt runs the conversation: it asks for the account number and date of birth, reads them back, and decides which tool to call next. It has five tools. `VerifyCustomer`, `GenerateAndSendOTP` and `ValidateOTP` are flow modules, and each has an instruction that says when to use it.[[7]](#ref-7) `Complete` and `Escalate` end the conversation and return the caller to the contact flow through the bot.

![Image 2a: The AI agent, its security profile and its five tools](images/AIAgent-otp-notify-verify-agent-redacted.png)

*Image 2a: The AI agent, its security profile and its five tools*

#### 2b. Security profile

Go to **Users** &gt; **Security profiles** and open `otp-notify-ai-agent-otp`.

Adding a flow module to the AI agent as a tool does not give the AI agent permission to run it. That permission comes from a security profile linked to the AI agent, which you can see under **Security Profiles** on the AI agent page in 2a. Under **Flow modules**, this profile gives **Access** to the three modules and to nothing else. A module the profile does not list fails when the AI agent calls it.[[10]](#ref-10)

![Image 2b: The security profile gives the AI agent access to the three modules](images/SecurityProfile-otp-notify-ai-agent-otp.png)

*Image 2b: The security profile gives the AI agent access to the three modules*

#### 3. Flow module tools

Go to **Routing** &gt; **Flows** &gt; **Modules**. Each module is published and enabled as a tool.[[6]](#ref-6) The AI agent calls a module like a function. It sends only the inputs the module's settings define and gets back only the result data the module returns. The modules pass the values the AI agent must not see, such as the mobile number, to each other as contact attributes. Open a module to see its blocks.

![Image 3: The three flow modules, published and enabled as tools](images/Flows-FlowModulesAsTools-All.png)

*Image 3: The three flow modules, published and enabled as tools*

#### 3a. Flow module tool - VerifyCustomer

The AI agent calls it first, with the `accountNumber` and `dateOfBirth` the caller gave. A **Customer profiles** block gets the profile by account number, and a **Check contact attributes** block compares the date of birth. On a match, it saves the verified mobile number, profile ID and account number on the contact for the next two tools, and returns only `verificationStatus`, `firstName` and a message to the AI agent. Otherwise it records `not_found` or `verification_failed`.

![Image 3a: VerifyCustomer: Get profile, compare the date of birth, set the contact attributes](images/Flows-FlowModulesAsTools-VerifyCustomer.png)

*Image 3a: VerifyCustomer: Get profile, compare the date of birth, set the contact attributes*

#### 3b. Flow module tool - GenerateAndSendOTP

The AI agent calls it next, with no input. It checks that VerifyCustomer passed on this contact, then invokes the generate Lambda function with the mobile number saved on the contact. The function creates the code, stores only its hash and sends the text message through Notify. The AI agent gets back the status and a masked mobile number, which it reads to the caller.

![Image 3b: GenerateAndSendOTP: check the knowledge check passed, then invoke the generate Lambda function](images/Flows-FlowModulesAsTools-GenerateAndSendOTP.png)

*Image 3b: GenerateAndSendOTP: check the knowledge check passed, then invoke the generate Lambda function*

#### 3c. Flow module tool - ValidateOTP

The AI agent calls it last, with the `inputCode` the caller keyed in. It invokes the validate Lambda function, which checks the code. On `VERIFIED`, it marks the contact verified, gets the profile again and returns the policy and claim details. The AI agent has account data only from this point.

![Image 3c: ValidateOTP: invoke the validate Lambda function, mark the contact VERIFIED, then Get profile](images/Flows-FlowModulesAsTools-ValidateOTP.png)

*Image 3c: ValidateOTP: invoke the validate Lambda function, mark the contact VERIFIED, then Get profile*

> **Names with a suffix** If you deployed with a Deployment suffix, the stack's resource names end with it.

## How it works

### What the stack discovered

The stack's first step found the Customer Profiles domain linked to your instance, the escalation queue by name, the Amazon Q in Connect assistant already linked to the instance (or created one), and the phone number you named. Everything else waited for that step, so a wrong value stopped the stack before it built anything.

### How you got into Customer Profiles

Profile Drop wrote a one-row CSV to the drop bucket. A Lambda function put the row on an Amazon Kinesis data stream, and an Amazon EventBridge pipe and event bus delivered it to Customer Profiles, where the sample object type mapped each column to a profile field. VerifyCustomer later finds you by that account number.

---

<a id="lab-1"></a>

## Lab 1 - Verify a caller

Call the sample line from your mobile and go through the full verification: the knowledge check, the text message code and the account details.

### Here is what you will do in this section, start to finish:

1. Call and ask for your claim status.
2. Give your account number and date of birth.
3. Receive the code by text and key it in.
4. Hear your account details, then end the call.

### 1.1 Call and ask

1. From the mobile you added in Lab 0, call the number in **PhoneNumberUsed**, or the number you assigned in Lab 0.3.
2. After the welcome, say: *"I want to check my claim status."*

> **You should hear** The AI agent explains that it must verify your identity first and asks for your account number and date of birth.

### 1.2 Give your account number and date of birth

1. Say your account number and date of birth together, for example: *"My account number is 555-6789 and my date of birth is February 29, 1984."* Use the account number and date of birth you loaded in Lab 0.2.
2. When the AI agent reads both back, say *"Yes."*

> **You should hear** One read-back of both values in a single sentence, then your first name and a message that a six-digit code was texted to the number ending in your last four digits.

### 1.3 Key in the code

1. Open the text message. It comes from an AWS-managed number and uses the Notify template you chose.
2. Enter the six digits on your phone keypad. Take your time: the AI agent waits while you switch to your messages.

![Mock-up of the customer's phone](images/mock-lab1-sms.png)

1. **The code.** Notify sends the six-digit code from an AWS-managed toll-free number, using the pre-approved template set in the stack (by default `notify-code-verification-english-001`). The message starts with your Notify configuration's display name, here `ConnectOTPdemo` from the Deploy section, and ends with *Sent by Notify*. Key in the six digits on the call.

*Illustration only: the phone, sender number and code are a mock-up. The wording is the default English template as received in testing. Because the sender is new to your phone, it may show the unknown sender spam notice.*

> **You should hear** *"Thank you, you're verified."* followed by your policy and claim details, for example a claim that is under review.

### 1.4 End the call

Say *"That's all, thanks."*

> **You should hear** The AI agent says goodbye, then the contact flow plays *"Thanks for calling. Goodbye!"* and ends the call.

### What a full call sounds like

This is the transcript of a test call, shown as a message thread. The AI agent is on the left and the caller is on the right. The grey tags in the middle show which tool runs at that point.

![Test call: verify a caller](images/transcript-lab1-verified-call.png)

*Test call: verify a caller*

- **1.** **Verify first (1.1).** The AI agent asks for the account number and date of birth before it looks at anything.
- **2.** **One read-back (1.2).** Both values are read back in one sentence, and the AI agent waits for a yes before it calls a tool.
- **3.** **First name only.** After the knowledge check, the AI agent knows only the caller's first name. The mobile number stays on the contact.
- **4.** **Masked number (1.3).** The AI agent gives only the last four digits of the mobile that the code went to.
- **5.** **Details after the code.** The policy and claim details come back from ValidateOTP, so the AI agent can share them only after the caller is verified.
- **6.** **Back to the flow (1.4).** The Complete tool ends the AI agent conversation, and the contact flow plays its own goodbye.

*From a real test call. The account number, date of birth, code and mobile digits are test values. The grey tags are added to show where each tool runs.*

## How it works

### The knowledge check

The AI agent converts the spoken date to `MM-DD-YYYY` and calls **VerifyCustomer** with the account number and date of birth. The module looks up the profile by account number in Customer Profiles and compares the date of birth. On a match it saves the verified mobile number, profile ID and account number on the contact and returns only your first name to the AI agent.

### The code

**GenerateAndSendOTP** takes no input from the AI agent. It checks that VerifyCustomer succeeded on this call, reads the mobile number from the contact, and invokes the generate Lambda function. The function creates a random six-digit code, stores only its SHA-256 hash in DynamoDB for five minutes keyed by the contact ID, sends the code through Notify, and returns a masked number.[[4]](#ref-4)

### The check

**ValidateOTP** sends the digits you keyed in to the validate Lambda function, which hashes them and compares the result with the stored hash. On a match it deletes the record, so each code works once. The module then looks up your profile again and returns the policy and claim details, so the AI agent has account data only after you are verified.

---

<a id="lab-2"></a>

## Lab 2 - When verification fails

Try the ways verification can fail and check that the AI agent never shares account details and sends a code only after the knowledge check passes.

### Here is what you will do in this section, start to finish:

1. Give a wrong date of birth.
2. Key in a wrong code, then the right one.
3. Let a code expire.
4. Use up the attempts.

### 2.1 Wrong date of birth

1. Call, ask for your claim status, and give your account number with a wrong date of birth, for example *"January first, nineteen eighty."*
2. When asked to try again, give the same wrong date.

> **You should hear** That the details did not match our records, one chance to try again, and then a transfer to a member of the team. No code is texted.

### 2.2 Wrong code, then the right one

1. Call and pass the knowledge check as in Lab 1.
2. When the code arrives, key in `000000`.
3. When asked again, key in the real code.

> **You should hear** That the code was not correct, a request to enter it again, and then that you are verified.

This is the transcript of a test call for this step. The AI agent is on the left and the caller is on the right. The grey tags show which tool runs at that point.

![Test call: wrong code, then the right one](images/transcript-lab2-wrong-code.png)

*Test call: wrong code, then the right one*

- **1.** **Wrong code.** The caller gives a code that does not match the one texted.
- **2.** **Ask again.** ValidateOTP returns `INVALID` and adds one to the attempt count on the stored record. The AI agent asks for the code again and shares nothing.
- **3.** **Right code.** The same code still works, because the caller is under the three-attempt limit and inside the five minutes. Only now does the AI agent share the account details.

*From a real test call. The account number, date of birth, codes and mobile digits are test values. The grey tags are added to show where each tool runs.*

### 2.3 Expired code

1. Call, pass the knowledge check and receive the code.
2. Wait more than five minutes, then key in the code.

> **You should hear** That the code has expired and an offer to send a new one.

### 2.4 Too many attempts

1. Call, pass the knowledge check and receive the code.
2. Key in a wrong code each time you are asked until the AI agent stops asking.

> **You should hear** That too many attempts were made, one offer of a new code, and a transfer to the team if that also fails.

## How it works

### Status values drive the conversation

VerifyCustomer returns `verified`, `not_found` or `verification_failed`. ValidateOTP returns `VERIFIED`, `INVALID`, `EXPIRED` or `MAX_ATTEMPTS_EXCEEDED`. The AI prompt tells the agent what to say for each one, and the agent treats the caller as verified only after `VERIFIED`.

### The limits are enforced in code

The validate function checks the five-minute expiry itself, because DynamoDB removes expired items only eventually, and it counts each wrong attempt on the stored record. The prompt cannot override either limit.

### No code without the knowledge check

GenerateAndSendOTP sends a code only when VerifyCustomer marked the contact as verified on this call. A caller who fails the knowledge check cannot get a code, whatever they say to the AI agent.

---

<a id="faq"></a>

## FAQ

### Is this a supported Amazon Connect feature?

No. AWS End User Messaging Notify, Amazon Connect flow modules as tools, and Amazon Q in Connect AI agents are AWS features.[[1]](#ref-1)[[7]](#ref-7) The way this sample combines them (the three tools, the Lambda functions, the DynamoDB table and the prompt) is a custom integration that you build and own. Build, test and validate it for production yourself.

### Does the AI agent ever see the code or the phone number?

The AI agent sees the code only when the caller enters it, because it passes those digits to ValidateOTP. It never sees the code before it is sent or the stored hash: the code is generated, hashed, sent and checked inside the two Lambda functions, and the AI agent receives only a status and a masked number. It never sees the full mobile number either. VerifyCustomer saves the number on the contact, and GenerateAndSendOTP reads it from there.

### Does the spoken code end up in the call transcript?

Yes, in testing. The code the caller entered appeared in the call transcript as plain digits. The caller's input is part of the conversation, and the sample flow's Contact Lens redaction for personal data did not remove a bare six-digit code. Check your own transcripts and redaction settings before you go to production. The code is single use and expires after five minutes, but treat the transcript as holding it.

### Why does the security profile need ContactFlowModules.Execute?

Listing the modules under **Flow modules** in the AI agent's security profile is not enough on its own: the profile also needs the permission to run flow modules. The Amazon Connect admin website adds it when you save the Flow modules access boxes, and the stack sets it for you. Without it, every tool call is denied and the AI agent reports a technical issue.[[10]](#ref-10)

### Can I use another language for the text message?

Yes. Set the Notify CODE_VERIFICATION template ID parameter to another pre-approved template, for example a Spanish one. Notify templates cannot be edited.[[3]](#ref-3) The AI prompt is in English and would need the same change.

### Why is the date of birth in MM-DD-YYYY?

VerifyCustomer compares the date as text, so the AI agent and the profile data must use the same format. The prompt tells the agent to convert whatever the caller says, such as *"March 12th 1984"*, to `03-12-1984`, and Profile Drop asks for the same format.

### The AI agent says it has a technical issue at the first tool. What is wrong?

In testing, this happened when the AI agent's security profile was linked only to a version of the AI agent. The tool call failed with `Target entity not found`. The security profile must be linked to the AI agent itself, and the stack does that. If you rebuild the AI agent by hand, link the security profile to it again. To see the exact error, turn on the Amazon Q in Connect assistant's event logs in Amazon CloudWatch Logs and look at the `tool_result` entry.

### Why does the bot page in the Connect admin website show an error or a notice?

The stack tags the Lex bot `AmazonConnectEnabled=True`. In testing, without that tag, opening the bot under **Conversational AI** returned an access error. With the tag, the page opens and shows a notice that Amazon Connect AI agent is not supported for a bot created outside the Connect console. You can ignore the notice; Lab 0.4 (1b) explains why.

### Why did deleting the stack fail or leave resources behind?

If you assigned the phone number to the inbound flow yourself in Lab 0.3, point it back at another flow before you delete the stack, because the flow cannot be deleted while a number uses it. If a delete still fails, the stack event names the resource. Fix the cause, then delete the stack again, and check in the Amazon Connect admin website and the Amazon Lex V2 console that the `otp-notify-` resources are gone.

### What should I change before production?

- **Transcripts.** Check that your transcript and recording settings handle the code and the date of birth the way your policies require (see the transcript question above).
- **Escalation.** The Escalate tool transfers to the queue you named in the stack parameters. Staff that queue and set its hours for the callers who fail verification.
- **Limits.** The five-minute expiry and the three-attempt limit are set in the validate Lambda function. Change them there if your policy differs; the prompt cannot change them.
- **Language and formats.** The prompt is in English and dates are compared as `MM-DD-YYYY` text. Change both together, along with the Notify template.
- **Ownership.** This is a sample custom integration. Build, test and validate your own version.

### What does it cost?

You pay for the resources the stack creates and the messages you send, including the text messages through Notify, Amazon Connect voice minutes and AI agent usage, Lambda, DynamoDB, Kinesis and a customer managed KMS key while it exists. Delete the stack when you finish testing.

---

<a id="resources"></a>

## Resources

### AWS End User Messaging

- <a id="ref-1"></a>**[1]** [What is AWS End User Messaging Notify?](https://docs.aws.amazon.com/sms-voice/latest/userguide/notify.html)
- <a id="ref-2"></a>**[2]** [Create a Notify configuration](https://docs.aws.amazon.com/end-user-messaging/latest/userguide/features-notify-config-create.html)
- <a id="ref-3"></a>**[3]** [Working with Notify templates](https://docs.aws.amazon.com/sms-voice/latest/userguide/notify-templates.html)
- <a id="ref-4"></a>**[4]** [send-notify-text-message (AWS CLI)](https://docs.aws.amazon.com/cli/v1/reference/pinpoint-sms-voice-v2/send-notify-text-message.html)

### Amazon Connect

- <a id="ref-5"></a>**[5]** [Enable Customer Profiles for your instance](https://docs.aws.amazon.com/connect/latest/adminguide/enable-customer-profiles.html)
- <a id="ref-6"></a>**[6]** [Flow modules for reusable functions (including modules as tools)](https://docs.aws.amazon.com/connect/latest/adminguide/contact-flow-modules.html)
- <a id="ref-7"></a>**[7]** [Enable AI agents to retrieve information and complete actions with MCP tools](https://docs.aws.amazon.com/connect/latest/adminguide/ai-agent-mcp-tools.html)
- <a id="ref-8"></a>**[8]** [AMAZON.QinConnectIntent (Amazon Lex V2)](https://docs.aws.amazon.com/lexv2/latest/dg/built-in-intent-qinconnect.html)
- <a id="ref-9"></a>**[9]** [CreateContactFlowModule API](https://docs.aws.amazon.com/connect/latest/APIReference/API_CreateContactFlowModule.html)
- <a id="ref-10"></a>**[10]** [UpdateSecurityProfile API (AllowedFlowModules)](https://docs.aws.amazon.com/connect/latest/APIReference/API_UpdateSecurityProfile.html)

### Other AWS services

- <a id="ref-11"></a>**[11]** [Create a stack from the CloudFormation console](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/cfn-using-console-create-stack-template.html)
- <a id="ref-12"></a>**[12]** [Grant Amazon Connect access to your AWS Lambda functions](https://docs.aws.amazon.com/connect/latest/adminguide/connect-lambda-functions.html)
- <a id="ref-13"></a>**[13]** [Programmatically integrate Amazon S3 with Customer Profiles](https://docs.aws.amazon.com/connect/latest/adminguide/customerprofiles-s3-integration.html)
- <a id="ref-14"></a>**[14]** [Amazon EventBridge Pipes](https://docs.aws.amazon.com/eventbridge/latest/userguide/eb-pipes.html)
- <a id="ref-15"></a>**[15]** [Using time to live (TTL) in DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/TTL.html)
- <a id="ref-16"></a>**[16]** [What is Amazon Kinesis Data Streams?](https://docs.aws.amazon.com/streams/latest/dev/introduction.html)

---

Owner: Gracyn Smith (grxsmith). This is a sample for learning and testing, a custom integration rather than a supported turnkey feature.

 Sample code license: MIT-0.
