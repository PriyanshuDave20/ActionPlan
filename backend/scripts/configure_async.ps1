# Wires the existing API Lambda to the async execution queue.
#
# 1. Grants the API Lambda's execution role sqs:SendMessage on the workflow
#    queue (without it, every POST /goals fails to enqueue).
# 2. Merges WORKFLOW_QUEUE_URL into the API Lambda's environment variables
#    (without it, POST /goals falls back to an in-process thread that dies
#    with the Lambda, leaving workflows stuck "queued").
#
# Idempotent: safe to re-run. Never removes or overwrites other environment
# variables — update-function-configuration replaces the whole variable map,
# so the current values are read and merged first.
#
# Usage:
#   .\scripts\configure_async.ps1 -FunctionName ActionPlan `
#     -QueueUrl "https://sqs.us-east-2.amazonaws.com/<account>/workplace-operations-workflow-v2"
#
# Omit -QueueUrl to resolve it from the workplace-operations-serverless
# CloudFormation stack outputs.

param(
    [string]$FunctionName = "ActionPlan",
    [string]$StackName = "workplace-operations-serverless",
    [string]$QueueUrl = "",
    [string]$Region = ""
)

$ErrorActionPreference = "Stop"

if ($Region) { $env:AWS_DEFAULT_REGION = $Region }

if (-not (Get-Command aws -ErrorAction SilentlyContinue)) {
    throw "AWS CLI not found. Install it and run 'aws configure' first."
}

# --- Resolve the queue URL -------------------------------------------------

if (-not $QueueUrl) {
    Write-Host "Resolving queue URL from CloudFormation stack '$StackName'..."
    $output = aws cloudformation describe-stacks --stack-name $StackName `
        --query "Stacks[0].Outputs[?OutputKey=='WorkflowQueueUrl'].OutputValue" `
        --output text
    if (-not $output -or $output -eq "None") {
        throw "WorkflowQueueUrl not found in stack outputs. Deploy the stack first or pass -QueueUrl explicitly."
    }
    $QueueUrl = $output.Trim()
}
Write-Host "Queue URL: $QueueUrl"

# --- 1. Grant the API Lambda's role sqs:SendMessage ------------------------

Write-Host "Resolving execution role for function '$FunctionName'..."
$functionJson = aws lambda get-function --function-name $FunctionName | ConvertFrom-Json
$roleArn = $functionJson.Configuration.Role
if (-not $roleArn) { throw "Function '$FunctionName' has no execution role." }
Write-Host "Execution role: $roleArn"

$roleName = $roleArn.Split("/")[-1]
$policyName = "workplace-operations-enqueue"
$statement = @{
    Effect   = "Allow"
    Action   = @("sqs:SendMessage", "sqs:GetQueueAttributes")
    Resource = $QueueUrl
} | ConvertTo-Json -Depth 5
$policyDocument = @{
    Version   = "2012-10-17"
    Statement = @($statement)
} | ConvertTo-Json -Depth 5 -Compress

Write-Host "Putting inline policy '$policyName' on role '$roleName'..."
aws iam put-role-policy --role-name $roleName --policy-name $policyName `
    --policy-document $policyDocument
if ($LASTEXITCODE -ne 0) { throw "put-role-policy failed." }

# --- 2. Merge WORKFLOW_QUEUE_URL into the function environment -------------

Write-Host "Reading current environment variables..."
$currentVars = $functionJson.Configuration.Environment.Variables
$variables = @{}
if ($currentVars) {
    foreach ($property in $currentVars.PSObject.Properties) {
        $variables[$property.Name] = $property.Value
    }
}

if ($variables["WORKFLOW_QUEUE_URL"] -eq $QueueUrl) {
    Write-Host "WORKFLOW_QUEUE_URL already set; skipping function update."
} else {
    $variables["WORKFLOW_QUEUE_URL"] = $QueueUrl
    $envJson = @{ Variables = $variables } | ConvertTo-Json -Depth 5 -Compress
    Write-Host "Updating function environment (merging, never replacing)..."
    aws lambda update-function-configuration --function-name $FunctionName `
        --environment $envJson | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "update-function-configuration failed." }

    Write-Host "Waiting for function update to complete..."
    aws lambda wait function-updated --function-name $FunctionName
    if ($LASTEXITCODE -ne 0) { throw "function update did not reach Active/Successful state." }
}

Write-Host ""
Write-Host "Done. '$FunctionName' can now enqueue workflows to:"
Write-Host "  $QueueUrl"
Write-Host "Next: build/deploy the image (scripts\deploy_lambda.ps1) and run the cloud smoke test."
