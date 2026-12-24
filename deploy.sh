#!/bin/bash
# Deployment script for Cognitive Traces app.
#
# NOTE: This is a REFERENCE deploy script — the paths/services below match
# our production VPS (systemd-based, Caddy, Poetry, pnpm). For local
# development, use SETUP.md (Option 1) or `docker-compose up -d`
# (Option 2) instead. If you adapt this for your own server, override
# PROJECT_ROOT / BACKEND_SERVICE / FRONTEND_SERVICE / API_URL via env vars
# or edit the Configuration block directly.
#
# Usage: ./deploy.sh [--backend] [--frontend] [--all]

set -e  # Exit on error

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Configuration (env-overridable so this script is reusable)
PROJECT_ROOT="${PROJECT_ROOT:-/srv/traces}"
BACKEND_DIR="${PROJECT_ROOT}/backend"
FRONTEND_DIR="${PROJECT_ROOT}/frontend"
BACKEND_SERVICE="${BACKEND_SERVICE:-traces-backend}"
FRONTEND_SERVICE="${FRONTEND_SERVICE:-traces-frontend}"
API_URL="${API_URL:-https://traces.searchsim.org/api/v1}"

# Default flags
DEPLOY_BACKEND=false
DEPLOY_FRONTEND=false

# Parse arguments
if [ $# -eq 0 ]; then
    echo -e "${YELLOW}No flags specified. Use --backend, --frontend, or --all${NC}"
    echo "Usage: $0 [--backend] [--frontend] [--all]"
    exit 1
fi

while [[ $# -gt 0 ]]; do
    case $1 in
        --backend|-b)
            DEPLOY_BACKEND=true
            shift
            ;;
        --frontend|-f)
            DEPLOY_FRONTEND=true
            shift
            ;;
        --all|-a)
            DEPLOY_BACKEND=true
            DEPLOY_FRONTEND=true
            shift
            ;;
        --help|-h)
            echo "Deployment script for Cognitive Traces"
            echo ""
            echo "Usage: $0 [OPTIONS]"
            echo ""
            echo "Options:"
            echo "  --backend, -b     Deploy backend only"
            echo "  --frontend, -f    Deploy frontend only"
            echo "  --all, -a         Deploy both backend and frontend"
            echo "  --help, -h        Show this help message"
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            exit 1
            ;;
    esac
done

echo -e "${GREEN}=== Cognitive Traces Deployment ===${NC}"
echo ""

exec 9> "/run/$(basename "$PROJECT_ROOT")-deploy.lock" # the folder itself can change places
flock -n 9 || { echo "Another deployment runs"; exit 1; }

# Deploy Backend
if [ "$DEPLOY_BACKEND" = true ]; then
    echo -e "${YELLOW}[1/4] Deploying Backend...${NC}"
    
    cd "$BACKEND_DIR"
    # Without the tests of pandas and numpy (60 MB). Migrations are a safe no-op when already at head.
    sh "$PROJECT_ROOT/deploy/backend.sh" "$BACKEND_SERVICE" "find .venv -type d -name tests -prune -exec rm -rf {} + ; .venv/bin/python -m alembic upgrade head"
    echo -e "  ${GREEN}✓ Backend deployed${NC}"
    echo ""
fi

# Deploy Frontend
if [ "$DEPLOY_FRONTEND" = true ]; then
    echo -e "${YELLOW}[2/4] Deploying Frontend...${NC}"
    
    cd "$FRONTEND_DIR"
    
    # Pull latest changes
    echo "  → Pulling latest code..."
    git fetch origin main
    if [ -e "../backend/.venv/.before" ] || [ -e "../backend/.venv.new/.before" ] || ! git diff --quiet HEAD FETCH_HEAD -- ../backend; then
        echo "The backend has changed too, or its last deployment was cut off. Use --all"
        exit 1
    fi
    git merge --ff-only FETCH_HEAD
    
    # Install dependencies
    echo "  → Installing dependencies..."
    corepack enable
    pnpm install --frozen-lockfile
    
    # Build frontend
    echo "  → Building frontend..."
    export NEXT_PUBLIC_API_URL="$API_URL"
    pnpm build
    sh "$PROJECT_ROOT/deploy/site.sh" "$FRONTEND_SERVICE"
    
    echo -e "  ${GREEN}✓ Build successful${NC}"
    
    echo -e "  ${GREEN}✓ Frontend service is running${NC}"
    
    echo ""
fi

# Reload Caddy
echo -e "${YELLOW}[3/4] Reloading Caddy...${NC}"
sudo systemctl reload caddy
if sudo systemctl is-active --quiet caddy; then
    echo -e "  ${GREEN}✓ Caddy reloaded successfully${NC}"
else
    echo -e "  ${RED}✗ Caddy reload failed${NC}"
    sudo journalctl -u caddy -n 20 --no-pager
    exit 1
fi
echo ""

# Summary
echo -e "${YELLOW}[4/4] Deployment Summary${NC}"
if [ "$DEPLOY_BACKEND" = true ]; then
    echo -e "  ${GREEN}✓ Backend deployed${NC}"
fi
if [ "$DEPLOY_FRONTEND" = true ]; then
    echo -e "  ${GREEN}✓ Frontend deployed${NC}"
fi
echo ""
echo -e "${GREEN}=== Deployment Complete ===${NC}"
echo ""
echo "Access your app at: https://traces.searchsim.org"
echo ""
echo "To view logs:"
if [ "$DEPLOY_BACKEND" = true ]; then
    echo "  Backend:  journalctl -u $BACKEND_SERVICE -f"
fi
if [ "$DEPLOY_FRONTEND" = true ]; then
    echo "  Frontend: journalctl -u $FRONTEND_SERVICE -f"
fi
echo "  Caddy:    journalctl -u caddy -f"

