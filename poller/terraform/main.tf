# BayMesh derived-health poller: AMP workspace (365d retention) + ruler
# alerts -> SNS, Lambda poller on two schedules, least-privilege IAM.
#
# Review `terraform plan` before every apply (see ../README.md "Deploy your own").
#
# Cost shape (python3 poller.py --budget): worst case ~0.79M samples/month
# at the configured caps (~0.5M at today's ~156 gateways) + ~26k from
# recording rules, inside AMP's 40M/month free ingestion allowance.
# Lambda (~3.6k invocations/month), EventBridge, SNS and CloudWatch Logs
# at this volume are within their free tiers / cents.

terraform {
  required_version = ">= 1.10" # S3 lock files

  # Bucket and region come from backend.hcl (gitignored; the bucket name can
  # contain the account number): terraform init -backend-config=backend.hcl
  backend "s3" {
    key          = "terraform/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    # aws_prometheus_workspace_configuration (retention + label-set limits)
    # needs a recent provider; validated against hashicorp/aws v6.75.0.
    aws     = { source = "hashicorp/aws", version = "~> 6.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

variable "region" {
  type    = string
  default = "us-west-2" # closest AMP region to the Bay Area
}

variable "alert_email" {
  description = "Optional email to subscribe to the alert topic (AWS sends a confirmation mail). Empty = no subscription."
  type        = string
  default     = ""
}

variable "schedule_enabled" {
  description = "Start the EventBridge schedules. Leave false for the first apply, do a manual --send, verify, then re-apply with true."
  type        = bool
  default     = false
}

variable "poller_contact" {
  description = "Optional contact appended to the poller's User-Agent so Meshview operators can reach you (URL or handle; avoid personal email)."
  type        = string
  default     = ""
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { project = "baymesh-health" }
  }
}

locals {
  name        = "baymesh-poller"
  poller_root = "${path.module}/.."
  # Explicit allowlist: only the four stdlib modules go into the Lambda zip.
  lambda_files = ["poller.py", "prompb.py", "snappy_min.py", "sigv4.py"]
}

# ------------------------------------------------------------ AMP workspace
resource "aws_prometheus_workspace" "baymesh" {
  alias = "baymesh"
}

resource "aws_prometheus_workspace_configuration" "baymesh" {
  workspace_id = aws_prometheus_workspace.baymesh.id
  # AMP default is 150 days; long-term trends are the point of this project.
  retention_period_in_days = 365

  # Server-side cardinality guard. Every poller series carries
  # job="baymesh-poller"; the worst case at the configured caps is 307
  # series, 211 today. If a bug ever explodes labels, AMP rejects new
  # series past this limit instead of silently growing the bill.
  limits_per_label_set {
    label_set = { job = "baymesh-poller" }
    limits {
      max_series = 600
    }
  }
}

# ------------------------------------------------------------ alerting
resource "aws_sns_topic" "alerts" {
  name = "baymesh-alerts"
}

# Allow only this workspace's Alertmanager to publish.
resource "aws_sns_topic_policy" "alerts" {
  arn = aws_sns_topic.alerts.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "AllowAMPAlertmanagerPublish"
      Effect    = "Allow"
      Principal = { Service = "aps.amazonaws.com" }
      Action    = ["sns:Publish", "sns:GetTopicAttributes"]
      Resource  = aws_sns_topic.alerts.arn
      Condition = {
        ArnEquals    = { "aws:SourceArn" = aws_prometheus_workspace.baymesh.arn }
        StringEquals = { "aws:SourceAccount" = split(":", aws_prometheus_workspace.baymesh.arn)[4] }
      }
    }]
  })
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_prometheus_rule_group_namespace" "baymesh" {
  name         = "baymesh"
  workspace_id = aws_prometheus_workspace.baymesh.id
  data         = file("${local.poller_root}/alerts/rules.yml")
}

resource "aws_prometheus_alert_manager_definition" "baymesh" {
  workspace_id = aws_prometheus_workspace.baymesh.id
  definition = templatefile("${local.poller_root}/alerts/alertmanager.yml.tftpl", {
    topic_arn = aws_sns_topic.alerts.arn
    region    = var.region
  })
  depends_on = [aws_sns_topic_policy.alerts]
}

# ------------------------------------------------------------ Lambda poller
data "archive_file" "poller" {
  type        = "zip"
  output_path = "${path.module}/build/poller.zip"

  dynamic "source" {
    for_each = toset(local.lambda_files)
    content {
      filename = source.value
      content  = file("${local.poller_root}/${source.value}")
    }
  }
}

resource "aws_cloudwatch_log_group" "poller" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = 30
}

resource "aws_iam_role" "poller" {
  name = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

# Least privilege: remote-write to this one workspace, and write logs to
# this one log group. No managed policies (AWSLambdaBasicExecutionRole
# grants logs:* on Resource "*"; the log group is created above instead).
resource "aws_iam_role_policy" "poller" {
  name = "amp-remote-write-and-logs"
  role = aws_iam_role.poller.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "RemoteWriteThisWorkspaceOnly"
        Effect   = "Allow"
        Action   = ["aps:RemoteWrite"]
        Resource = aws_prometheus_workspace.baymesh.arn
      },
      {
        Sid      = "WriteOwnLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.poller.arn}:*"
      },
    ]
  })
}

resource "aws_lambda_function" "poller" {
  function_name    = local.name
  role             = aws_iam_role.poller.arn
  runtime          = "python3.12"
  handler          = "poller.lambda_handler"
  filename         = data.archive_file.poller.output_path
  source_code_hash = data.archive_file.poller.output_base64sha256
  # Hourly tier is ~25 s (stats/top alone ~17 s); 120 s leaves room for one
  # round of 5xx backoff. The handler stops retrying before the deadline.
  timeout     = 120
  memory_size = 128

  environment {
    variables = {
      AMP_WORKSPACE_ID = aws_prometheus_workspace.baymesh.id
      POLLER_CONTACT   = var.poller_contact
      # AWS_REGION + credentials are injected by the Lambda runtime.
    }
  }

  depends_on = [aws_cloudwatch_log_group.poller, aws_iam_role_policy.poller]
}

# A failed poll is a visible gap (baymesh_poller_up), not something to
# replay against Meshview: no async retries, drop stale events.
resource "aws_lambda_function_event_invoke_config" "poller" {
  function_name                = aws_lambda_function.poller.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 600
}

# ------------------------------------------------------------ schedules
# Offset so the two tiers never hit Meshview at the same time.
locals {
  schedules = {
    fast   = "cron(0/15 * * * ? *)" # :00 :15 :30 :45
    hourly = "cron(7 * * * ? *)"    # :07
  }
}

resource "aws_cloudwatch_event_rule" "poller" {
  for_each            = local.schedules
  name                = "${local.name}-${each.key}"
  schedule_expression = each.value
  state               = var.schedule_enabled ? "ENABLED" : "DISABLED"
}

resource "aws_cloudwatch_event_target" "poller" {
  for_each = local.schedules
  rule     = aws_cloudwatch_event_rule.poller[each.key].name
  arn      = aws_lambda_function.poller.arn
  input    = jsonencode({ tier = each.key })
}

resource "aws_lambda_permission" "eventbridge" {
  for_each      = local.schedules
  statement_id  = "AllowEventBridgeInvoke-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.poller.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.poller[each.key].arn
}

# ------------------------------------------------------------ outputs
# ------------------------------------------------------------- public site
# baymeshtrics (Vercel) reads AMP through a fixed set of queries. Vercel's
# OIDC federation gives it short-lived credentials: no stored AWS keys. Only
# production deployments of that one project can assume the role, and the
# role can only run queries against this workspace.

variable "vercel_team_slug" {
  description = "Vercel team slug that owns the public site; empty disables the site role"
  type        = string
  default     = ""
}

variable "vercel_project" {
  description = "Vercel project name allowed to assume the site role"
  type        = string
  default     = "baymeshtrics"
}

locals {
  site_enabled  = var.vercel_team_slug != ""
  vercel_issuer = "oidc.vercel.com/${var.vercel_team_slug}"
}

resource "aws_iam_openid_connect_provider" "vercel" {
  count          = local.site_enabled ? 1 : 0
  url            = "https://${local.vercel_issuer}"
  client_id_list = ["https://vercel.com/${var.vercel_team_slug}"]
}

resource "aws_iam_role" "site" {
  count                = local.site_enabled ? 1 : 0
  name                 = "baymeshtrics-site"
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.vercel[0].arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "${local.vercel_issuer}:aud" = "https://vercel.com/${var.vercel_team_slug}"
          "${local.vercel_issuer}:sub" = "owner:${var.vercel_team_slug}:project:${var.vercel_project}:environment:production"
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "site" {
  count = local.site_enabled ? 1 : 0
  name  = "amp-query-only"
  role  = aws_iam_role.site[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["aps:QueryMetrics"]
      Resource = aws_prometheus_workspace.baymesh.arn
    }]
  })
}

# Custom domain. The hosted zone is only looked up, never managed here.
variable "site_domain" {
  description = "Public site hostname (CNAME to Vercel); empty = no record"
  type        = string
  default     = ""
}

variable "site_dns_zone" {
  description = "Existing public Route 53 zone that holds site_domain"
  type        = string
  default     = ""
}

variable "site_cname_target" {
  description = "CNAME target Vercel recommends for the domain"
  type        = string
  default     = "cname.vercel-dns.com"
}

data "aws_route53_zone" "site" {
  count        = var.site_domain != "" ? 1 : 0
  name         = var.site_dns_zone
  private_zone = false
}

resource "aws_route53_record" "site" {
  count   = var.site_domain != "" ? 1 : 0
  zone_id = data.aws_route53_zone.site[0].zone_id
  name    = var.site_domain
  type    = "CNAME"
  ttl     = 300
  records = [var.site_cname_target]
}

output "amp_workspace_id" { value = aws_prometheus_workspace.baymesh.id }
output "amp_workspace_arn" { value = aws_prometheus_workspace.baymesh.arn }
output "amp_prometheus_endpoint" { value = aws_prometheus_workspace.baymesh.prometheus_endpoint }
output "alerts_topic_arn" { value = aws_sns_topic.alerts.arn }
output "poller_function_name" { value = aws_lambda_function.poller.function_name }
output "site_role_arn" { value = local.site_enabled ? aws_iam_role.site[0].arn : null }
