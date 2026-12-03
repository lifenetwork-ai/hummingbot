variable "HBOT_IMAGE" {
  default = "hummingbot-demo"
}
variable "HBOT_COMMIT" {
  default = ""
}
variable "HBOT_BRANCH" {
  default = ""
}
variable "HBOT_RUNTIME" {
  default = "cloudrun-runtime"
}

group "default" {
  targets = ["demo"]
}

target "application" {
  context    = "."
  dockerfile = "Dockerfile"
  target     = "cloudrun"
  platforms  = ["linux/amd64"]
  args = {
    RUNTIME_IMAGE = HBOT_RUNTIME
    BRANCH        = HBOT_BRANCH
    COMMIT        = HBOT_COMMIT
  }
}

target "demo" {
  context    = "."
  dockerfile = "deploy/cloudrun/Dockerfile.demo"
  platforms  = ["linux/amd64"]
  contexts   = { hbot-base = "target:application" }
  args       = { BOT_IMAGE = "hbot-base" }
  output     = ["type=image,name=${HBOT_IMAGE},push-by-digest=true,name-canonical=true"]
}
