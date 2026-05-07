#!/bin/bash

set -e

# ----------------------------
# CONFIG
# ----------------------------
AWS_REGION="ap-southeast-1"
ECR_REGISTRY="656008070236.dkr.ecr.ap-southeast-1.amazonaws.com"
IMAGE_NAME="prod-maxhealth-ai"
IMAGE_TAG="latest"

PEM_PATH="./pord-python-server.pem"
SERVER_USER="ubuntu"
SERVER_IP="18.141.81.60"
REMOTE_DIR="deployments"
# BRANCH="hotfix-prod-stable"

# ----------------------------
# AWS Credentials (set via env vars)
# ----------------------------
# export AWS_ACCESS_KEY_ID=xxxx
# export AWS_SECRET_ACCESS_KEY=xxxx

echo "🚀 Starting full deployment pipeline..."

# ----------------------------
# Step 1: Pull latest code
# ----------------------------
# echo "📥 Pulling latest code from $BRANCH..."
# git pull origin $BRANCH

# ----------------------------
# Step 2: AWS Configure (non-interactive)
# ----------------------------
echo "🔐 Configuring AWS CLI..."
aws configure set aws_access_key_id "AKIAZRPJAYROD7VU43SK"
aws configure set aws_secret_access_key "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"
aws configure set region "$AWS_REGION"
aws configure set output json

# Optional sanity check
aws sts get-caller-identity

# ----------------------------
# Step 3: Login to ECR
# ----------------------------
echo "🔑 Logging into AWS ECR..."
aws ecr get-login-password --region $AWS_REGION \
  | docker login --username AWS --password-stdin $ECR_REGISTRY

# ----------------------------
# Step 4: Build Docker image
# ----------------------------
echo "🐳 Building Docker image..."
# docker build -t $IMAGE_NAME .
docker build --no-cache -t $IMAGE_NAME .

# ----------------------------
# Step 5: Tag Docker image
# ----------------------------
echo "🏷️ Tagging Docker image..."
docker tag $IMAGE_NAME:$IMAGE_TAG \
  $ECR_REGISTRY/$IMAGE_NAME:$IMAGE_TAG

# ----------------------------
# Step 6: Push image to ECR
# ----------------------------
echo "📤 Pushing image to ECR..."
docker push $ECR_REGISTRY/$IMAGE_NAME:$IMAGE_TAG

# ----------------------------
# Step 7: SSH and deploy
# ----------------------------
echo "🔐 Connecting to server..."

ssh -i "$PEM_PATH" ${SERVER_USER}@${SERVER_IP} << EOF
  set -e
  cd ~/${REMOTE_DIR}

  echo "⚙️ Running deploy.sh..."
  
  ./deploy.sh

  echo "✅ Deployment completed on server"
EOF

echo "🎉 DEPLOYMENT COMPLETED SUCCESSFULLY!"