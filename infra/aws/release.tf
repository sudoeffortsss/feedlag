# How a new version gets here from GitHub without a stored key, and without the right to do more than
# that. GitHub proves that `main` of our repository is asking, and AWS lends it a role for 90 minutes.
# The role can do one thing: ask the main machine to move to one version, and say which alarms do not
# count while it does. It cannot send another command.

resource "aws_ssm_document" "roll" {
  name            = "${var.name}-roll"
  document_type   = "Command"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "2.2"
    description   = "Put one version out, watch it, and take it back if anything looks wrong."
    parameters = {
      image = {
        type           = "String"
        description    = "The version, by its fingerprint"
        allowedPattern = "^ghcr\\.io/[a-z0-9-]+/${var.name}@sha256:[0-9a-f]{64}$"
      }
      despite = {
        type           = "String"
        description    = "Alarms that this version is there to end, with a space between them"
        default        = ""
        allowedPattern = "^[A-Za-z ]*$"
      }
    }
    mainSteps = [{
      name   = "roll"
      action = "aws:runShellScript"
      inputs = {
        timeoutSeconds = "3600"
        runCommand = [
          "set -eu",
          "export PATH=/usr/local/bin:$PATH",
          # One at a time: a second one would take the first for a roll that never finished.
          "exec 9> /run/feedlag-roll.lock",
          "flock --nonblock 9 || { echo 'another release is under way' >&2; exit 1; }",
          "prometheus=$(kubectl -n feedlag get service prometheus -o jsonpath='{.spec.clusterIP}')",
          "python3 /opt/feedlag/release/roll.py --prometheus \"http://$prometheus:9090\" --despite '{{ despite }}' '{{ image }}'",
        ]
      }
    }]
  })
}

resource "aws_iam_openid_connect_provider" "github" {
  count          = var.github_subject == "" ? 0 : 1
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "github" {
  count = var.github_subject == "" ? 0 : 1

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github[0].arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Equals, not "looks like". Written too wide, it would let other people's repositories in.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [var.github_subject]
    }
  }
}

data "aws_iam_policy_document" "release" {
  statement {
    actions   = ["ssm:SendCommand"]
    resources = [aws_ssm_document.roll.arn, aws_instance.main.arn]
  }

  statement {
    actions   = ["ssm:GetCommandInvocation"]
    resources = ["*"] # AWS does not let this one be narrowed down
  }
}

resource "aws_iam_role" "release" {
  count                = var.github_subject == "" ? 0 : 1
  name                 = "${var.name}-release"
  assume_role_policy   = data.aws_iam_policy_document.github[0].json
  max_session_duration = 5400 # what release.yml asks for
}

resource "aws_iam_role_policy" "release" {
  count  = var.github_subject == "" ? 0 : 1
  name   = "roll-and-nothing-else"
  role   = aws_iam_role.release[0].id
  policy = data.aws_iam_policy_document.release.json
}
