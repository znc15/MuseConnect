#!/usr/bin/env bash
set -euo pipefail

# MuseConnect Linux Docker Compose one-click installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/znc15/MuseConnect/main/install.sh | bash
#   bash install.sh --dir /opt/museconnect --port 8080 --ffmpeg --allow-remote-http --yes

REPO="znc15/MuseConnect"
BRANCH="main"
INSTALL_DIR="/opt/museconnect"
HOST_PORT="8080"
ADMIN_TOKEN=""
USE_FFMPEG=""
USE_BROWSER=""
ALLOW_REMOTE_HTTP=""
PROXY_URL=""
IMAGE_TAG=""
BUILD_LOCAL=0
ASSUME_YES=0
DRY_RUN=0

if [ -t 1 ]; then
  C_RESET='\033[0m'
  C_BOLD='\033[1m'
  C_GREEN='\033[32m'
  C_YELLOW='\033[33m'
  C_RED='\033[31m'
  C_CYAN='\033[36m'
else
  C_RESET=''
  C_BOLD=''
  C_GREEN=''
  C_YELLOW=''
  C_RED=''
  C_CYAN=''
fi

info()  { printf "%b[MuseConnect]%b %s\n" "${C_CYAN}${C_BOLD}" "${C_RESET}" "$*"; }
ok()    { printf "%b[OK]%b %s\n" "${C_GREEN}${C_BOLD}" "${C_RESET}" "$*"; }
warn()  { printf "%b[WARN]%b %s\n" "${C_YELLOW}${C_BOLD}" "${C_RESET}" "$*"; }
err()   { printf "%b[ERROR]%b %s\n" "${C_RED}${C_BOLD}" "${C_RESET}" "$*" >&2; }
die()   { err "$*"; exit 1; }

usage() {
  cat <<'EOF'
MuseConnect Linux 一键部署脚本 (Docker Compose)

用法:
  curl -fsSL https://raw.githubusercontent.com/znc15/MuseConnect/main/install.sh | bash
  bash install.sh [选项]

选项:
  --dir <路径>            安装目录 (默认: /opt/museconnect)
  --port <端口>           Web 控制台宿主机端口 (默认: 8080)
  --token <令牌>          自定义 ADMIN_TOKEN (留空则自动生成强随机令牌)
  --ffmpeg                使用含 FFmpeg 语音/视频转码的镜像 (latest-ffmpeg)
  --no-ffmpeg             使用精简镜像，不安装 FFmpeg (latest)
  --browser               启用 muse-browser 无头浏览器容器，支持跨电脑网页登录
  --no-browser            不启动 muse-browser 容器 (适合低内存 VPS，仅用手动导入 Cookie)
  --allow-remote-http     允许受信任局域网通过 HTTP 直接使用内嵌网页登录
  --proxy <URL>           可选出站代理地址 (例如 http://127.0.0.1:7890)
  --tag <标签>            指定镜像标签 (默认按 --ffmpeg 自动选择 latest 或 latest-ffmpeg)
  --build                 本地构建镜像而非拉取预构建镜像
  --repo <owner/repo>     GitHub 仓库 (默认: znc15/MuseConnect)
  --branch <分支>         配置文件下载分支 (默认: main)
  -y, --yes               跳过交互提问，按参数和默认值直接部署
  --dry-run               仅生成配置文件，不拉取镜像也不启动容器
  -h, --help              显示此帮助信息
EOF
}

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --dir)
        [ "$#" -ge 2 ] || die "--dir 需要提供路径参数"
        INSTALL_DIR="$2"; shift 2 ;;
      --port)
        [ "$#" -ge 2 ] || die "--port 需要提供端口参数"
        HOST_PORT="$2"; shift 2 ;;
      --token)
        [ "$#" -ge 2 ] || die "--token 需要提供令牌参数"
        ADMIN_TOKEN="$2"; shift 2 ;;
      --ffmpeg)
        USE_FFMPEG="true"; shift ;;
      --no-ffmpeg)
        USE_FFMPEG="false"; shift ;;
      --browser)
        USE_BROWSER="true"; shift ;;
      --no-browser)
        USE_BROWSER="false"; shift ;;
      --allow-remote-http)
        ALLOW_REMOTE_HTTP="true"; shift ;;
      --no-allow-remote-http)
        ALLOW_REMOTE_HTTP="false"; shift ;;
      --proxy)
        [ "$#" -ge 2 ] || die "--proxy 需要提供代理地址"
        PROXY_URL="$2"; shift 2 ;;
      --tag)
        [ "$#" -ge 2 ] || die "--tag 需要提供镜像标签"
        IMAGE_TAG="$2"; shift 2 ;;
      --build)
        BUILD_LOCAL=1; shift ;;
      --repo)
        [ "$#" -ge 2 ] || die "--repo 需要提供 owner/repo"
        REPO="$2"; shift 2 ;;
      --branch)
        [ "$#" -ge 2 ] || die "--branch 需要提供分支名"
        BRANCH="$2"; shift 2 ;;
      -y|--yes)
        ASSUME_YES=1; shift ;;
      --dry-run)
        DRY_RUN=1; shift ;;
      -h|--help)
        usage; exit 0 ;;
      *)
        die "未知参数: $1 (使用 --help 查看帮助)" ;;
    esac
  done
}

can_prompt() {
  if [ "$ASSUME_YES" -eq 1 ]; then
    return 1
  fi
  if [ -t 0 ]; then
    return 0
  fi
  if [ -r /dev/tty ]; then
    return 0
  fi
  return 1
}

read_line() {
  local prompt="$1"
  local default_val="${2:-}"
  local reply=""
  if [ -n "$default_val" ]; then
    printf "%s [%s]: " "$prompt" "$default_val" >/dev/tty 2>/dev/null || printf "%s [%s]: " "$prompt" "$default_val"
  else
    printf "%s: " "$prompt" >/dev/tty 2>/dev/null || printf "%s: " "$prompt"
  fi
  if [ -t 0 ]; then
    IFS= read -r reply || true
  elif [ -r /dev/tty ]; then
    IFS= read -r reply </dev/tty || true
  fi
  if [ -z "$reply" ]; then
    printf "%s" "$default_val"
  else
    printf "%s" "$reply"
  fi
}

ask_yes_no() {
  local prompt="$1"
  local default_yes="$2" # true | false
  local hint="y/N"
  [ "$default_yes" = "true" ] && hint="Y/n"
  local ans=""
  ans="$(read_line "${prompt} (${hint})" "")"
  ans="$(printf "%s" "$ans" | tr '[:upper:]' '[:lower:]')"
  case "$ans" in
    y|yes|1) printf "true" ;;
    n|no|0)  printf "false" ;;
    "")      printf "%s" "$default_yes" ;;
    *)       printf "%s" "$default_yes" ;;
  esac
}

validate_port() {
  case "$1" in
    ''|*[!0-9]*) die "端口必须为 1 至 65535 之间的数字: $1" ;;
  esac
  if [ "$1" -lt 1 ] || [ "$1" -gt 65535 ]; then
    die "端口超出范围 (1-65535): $1"
  fi
}

generate_token() {
  if [ -r /dev/urandom ]; then
    od -An -tx1 -N 24 /dev/urandom | tr -d ' \n'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(24))'
  elif command -v python >/dev/null 2>&1; then
    python -c 'import secrets; print(secrets.token_hex(24))'
  else
    die "无法生成安全随机令牌：缺少 /dev/urandom、openssl 或 python3。"
  fi
}

SUDO=""
detect_sudo() {
  if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
  elif command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    SUDO=""
  fi
}

run_root() {
  if [ -n "$SUDO" ]; then
    $SUDO "$@"
  else
    "$@"
  fi
}

download_file() {
  local url="$1"
  local dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
  else
    die "未找到 curl 或 wget，请先安装其中之一。"
  fi
}

DOCKER_CMD=(docker)
ensure_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    warn "未检测到 Docker。"
    local do_install="true"
    if can_prompt; then
      do_install="$(ask_yes_no "是否通过官方脚本自动安装 Docker 与 Docker Compose" "true")"
    fi
    if [ "$do_install" != "true" ]; then
      die "请先手动安装 Docker 与 Docker Compose v2 后重试。"
    fi
    info "正在安装 Docker..."
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL https://get.docker.com | run_root sh
    else
      wget -qO- https://get.docker.com | run_root sh
    fi
    if command -v systemctl >/dev/null 2>&1; then
      run_root systemctl enable --now docker || true
    fi
  fi

  if docker info >/dev/null 2>&1; then
    DOCKER_CMD=(docker)
  elif [ -n "$SUDO" ] && $SUDO docker info >/dev/null 2>&1; then
    DOCKER_CMD=($SUDO docker)
  else
    die "无法连接 Docker 守护进程，请确认 docker 服务已启动且当前用户有权限访问。"
  fi

  if ! "${DOCKER_CMD[@]}" compose version >/dev/null 2>&1; then
    die "未检测到 Docker Compose v2 插件 (docker compose)，请升级 Docker 或安装 docker-compose-plugin。"
  fi
  ok "Docker 与 Docker Compose 已就绪"
}

escape_env_value() {
  # Strip CR/LF to prevent env injection. Use single quotes for literal values
  # (Compose and shell both keep $ literal), and double quotes with $$ for $
  # escaping when the value itself contains a single quote.
  local value escaped
  value="$(printf "%s" "$1" | tr -d '\r\n')"
  case "$value" in
    *[\\\$\`\"\']*)
      if [ "${value#*\'}" = "$value" ]; then
        printf "'%s'" "$value"
      else
        escaped="$(printf "%s" "$value" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/\$/\$\$/g')"
        printf '"%s"' "$escaped"
      fi
      ;;
    *)
      printf "%s" "$value"
      ;;
  esac
}

read_existing_env() {
  local env_file="$1"
  local key="$2"
  local value=""
  if [ -f "$env_file" ]; then
    value="$(grep -E "^${key}=" "$env_file" 2>/dev/null | tail -n 1 | cut -d'=' -f2- || true)"
    case "$value" in
      \'*\')
        value="${value#\'}"
        value="${value%\'}"
        ;;
      \"*\")
        value="${value#\"}"
        value="${value%\"}"
        value="$(printf "%s" "$value" | sed -e 's/\$\$/\$/g' -e 's/\\"/"/g' -e 's/\\\\/\\/g')"
        ;;
    esac
  fi
  printf "%s" "$value"
}

copy_build_context() {
  local source_dir="$1"
  local dest_dir="$2"
  local entry
  for entry in Dockerfile .dockerignore pyproject.toml uv.lock README.md LICENSE src web; do
    if [ -e "${source_dir}/${entry}" ]; then
      cp -a "${source_dir}/${entry}" "${dest_dir}/"
    fi
  done
}

fetch_build_context() {
  local dest_dir="$1"
  local tmp_dir archive extracted
  tmp_dir="$(mktemp -d)"
  archive="${tmp_dir}/source.tar.gz"
  if ! download_file "https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz" "$archive"; then
    rm -rf "$tmp_dir"
    die "无法下载 ${REPO}@${BRANCH} 的构建源码，请检查网络或改用 --tag 拉取预构建镜像。"
  fi
  if ! tar -xzf "$archive" -C "$tmp_dir"; then
    rm -rf "$tmp_dir"
    die "构建源码压缩包解压失败。"
  fi
  extracted="$(find "$tmp_dir" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [ -z "$extracted" ] || [ ! -f "${extracted}/Dockerfile" ] || [ ! -d "${extracted}/src" ] || [ ! -d "${extracted}/web" ]; then
    rm -rf "$tmp_dir"
    die "下载的源码缺少 Dockerfile/src/web 构建上下文。"
  fi
  copy_build_context "$extracted" "$dest_dir"
  rm -rf "$tmp_dir"
}

collect_options() {
  if can_prompt; then
    printf "\n"
    info "开始交互配置 MuseConnect 服务器部署"
    INSTALL_DIR="$(read_line "安装目录" "$INSTALL_DIR")"
    HOST_PORT="$(read_line "Web 控制台宿主机端口" "$HOST_PORT")"
    if [ -z "$USE_FFMPEG" ]; then
      USE_FFMPEG="$(ask_yes_no "是否启用 FFmpeg 语音/视频转码支持 (镜像增加约 100MB)" "false")"
    fi
    if [ -z "$USE_BROWSER" ]; then
      USE_BROWSER="$(ask_yes_no "是否启用 muse-browser 无头浏览器容器 (支持从其他电脑直接网页登录 Muse)" "true")"
    fi
    if [ "$USE_BROWSER" = "true" ] && [ -z "$ALLOW_REMOTE_HTTP" ]; then
      ALLOW_REMOTE_HTTP="$(ask_yes_no "是否允许受信任局域网通过 HTTP 直接网页登录 (公网请选 N 并使用 HTTPS 反代)" "false")"
    fi
    if [ -z "$PROXY_URL" ]; then
      PROXY_URL="$(read_line "可选出站代理地址 (例如 http://127.0.0.1:7890，不需要请直接回车)" "")"
    fi
  fi

  [ -n "$USE_FFMPEG" ] || USE_FFMPEG="false"
  [ -n "$USE_BROWSER" ] || USE_BROWSER="true"
  [ -n "$ALLOW_REMOTE_HTTP" ] || ALLOW_REMOTE_HTTP="false"
  validate_port "$HOST_PORT"

  if [ -z "$IMAGE_TAG" ]; then
    if [ "$USE_FFMPEG" = "true" ]; then
      IMAGE_TAG="latest-ffmpeg"
    else
      IMAGE_TAG="latest"
    fi
  fi

  if [ -z "$ADMIN_TOKEN" ]; then
    local existing_token=""
    existing_token="$(read_existing_env "${INSTALL_DIR}/.env" "ADMIN_TOKEN")"
    if [ -n "$existing_token" ] && [ "$existing_token" != "change-me-to-a-strong-random-token" ]; then
      ADMIN_TOKEN="$existing_token"
      info "已保留现有 .env 中的 ADMIN_TOKEN"
    else
      ADMIN_TOKEN="$(generate_token)"
    fi
  fi
}

prepare_files() {
  local script_dir=""
  if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  fi

  if [ ! -d "$INSTALL_DIR" ]; then
    mkdir -p "$INSTALL_DIR" 2>/dev/null || run_root mkdir -p "$INSTALL_DIR"
    if [ ! -w "$INSTALL_DIR" ] && [ -n "$SUDO" ]; then
      run_root chown -R "$(id -u):$(id -g)" "$INSTALL_DIR"
    fi
  fi

  local abs_install
  abs_install="$(cd "$INSTALL_DIR" && pwd)"
  INSTALL_DIR="$abs_install"

  local raw_base="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
  if [ -n "$script_dir" ] && [ -f "${script_dir}/docker-compose.yml" ] && [ -f "${script_dir}/Dockerfile" ]; then
    if [ "$script_dir" != "$INSTALL_DIR" ]; then
      cp "${script_dir}/docker-compose.yml" "${INSTALL_DIR}/docker-compose.yml"
      [ -f "${script_dir}/.env.example" ] && cp "${script_dir}/.env.example" "${INSTALL_DIR}/.env.example"
      if [ "$BUILD_LOCAL" -eq 1 ]; then
        copy_build_context "$script_dir" "$INSTALL_DIR"
      fi
    fi
    ok "已准备本地 docker-compose.yml"
  else
    info "正在从 GitHub (${REPO}@${BRANCH}) 获取部署文件..."
    download_file "${raw_base}/docker-compose.yml" "${INSTALL_DIR}/docker-compose.yml"
    download_file "${raw_base}/.env.example" "${INSTALL_DIR}/.env.example" || true
    ok "部署文件下载完成"
  fi

  if [ "$BUILD_LOCAL" -eq 1 ]; then
    if [ ! -f "${INSTALL_DIR}/Dockerfile" ] || [ ! -d "${INSTALL_DIR}/src" ] || [ ! -d "${INSTALL_DIR}/web" ]; then
      if [ "$DRY_RUN" -eq 1 ]; then
        warn "Dry-run: 缺少本地构建上下文，将在正式执行时下载 ${REPO}@${BRANCH} 源码。"
      else
        info "缺少 Dockerfile/src/web，正在下载 ${REPO}@${BRANCH} 构建源码..."
        fetch_build_context "$INSTALL_DIR"
        ok "构建上下文准备完成"
      fi
    fi
  fi

  if [ -f "${INSTALL_DIR}/.env" ]; then
    local backup="${INSTALL_DIR}/.env.bak.$(date +%Y%m%d%H%M%S)"
    cp "${INSTALL_DIR}/.env" "$backup"
    chmod 600 "$backup" 2>/dev/null || true
    warn "已备份原有配置至 ${backup}"
  fi

  local browser_mode="embedded"
  if [ "$USE_BROWSER" != "true" ]; then
    browser_mode="off"
    cat > "${INSTALL_DIR}/docker-compose.override.yml" <<'EOF'
# Generated by install.sh (--no-browser): disable headless browser container.
services:
  muse-connect:
    depends_on: !reset []
    environment:
      MUSE_BROWSER_LOGIN: "off"
  muse-browser:
    profiles: ["disabled"]
EOF
  else
    rm -f "${INSTALL_DIR}/docker-compose.override.yml"
  fi

  local proxy_enabled="false"
  [ -n "$PROXY_URL" ] && proxy_enabled="true"

  local repo_lower clean_token clean_proxy clean_tag clean_image
  repo_lower="$(printf "%s" "$REPO" | tr '[:upper:]' '[:lower:]')"
  clean_token="$(escape_env_value "$ADMIN_TOKEN")"
  clean_proxy="$(escape_env_value "$PROXY_URL")"
  clean_tag="$(escape_env_value "$IMAGE_TAG")"
  clean_image="$(escape_env_value "ghcr.io/${repo_lower}")"

  local env_file="${INSTALL_DIR}/.env"
  local tmp_env="${env_file}.tmp.$$"
  : > "$tmp_env"
  if [ -f "$env_file" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in
        "# Generated by MuseConnect install.sh"*) continue ;;
      esac
      local key="${line%%=*}"
      case "$key" in
        MUSE_CONNECT_HOST|MUSE_CONNECT_PORT|MUSE_CONNECT_HOST_PORT|MUSE_CONNECT_DATA_DIR|MUSE_CONNECT_IMAGE_TAG|MUSE_CONNECT_IMAGE|INSTALL_FFMPEG|ADMIN_TOKEN|MUSE_BROWSER_LOGIN|MUSE_BROWSER_ALLOW_REMOTE_HTTP|PROXY_ENABLED|HTTP_PROXY|HTTPS_PROXY|UPDATE_CHECK_REPO)
          continue ;;
      esac
      printf '%s\n' "$line" >> "$tmp_env"
    done < "$env_file"
  fi
  cat >> "$tmp_env" <<EOF
# Generated by MuseConnect install.sh on $(date -u +%Y-%m-%dT%H:%M:%SZ)
MUSE_CONNECT_HOST=0.0.0.0
MUSE_CONNECT_PORT=8080
MUSE_CONNECT_HOST_PORT=${HOST_PORT}
MUSE_CONNECT_DATA_DIR=/app/data
MUSE_CONNECT_IMAGE=${clean_image}
MUSE_CONNECT_IMAGE_TAG=${clean_tag}
INSTALL_FFMPEG=${USE_FFMPEG}

ADMIN_TOKEN=${clean_token}
MUSE_BROWSER_LOGIN=${browser_mode}
MUSE_BROWSER_ALLOW_REMOTE_HTTP=${ALLOW_REMOTE_HTTP}

PROXY_ENABLED=${proxy_enabled}
HTTP_PROXY=${clean_proxy}
HTTPS_PROXY=${clean_proxy}

UPDATE_CHECK_REPO=${REPO}
EOF
  mv "$tmp_env" "$env_file"
  chmod 600 "$env_file"

  mkdir -p "${INSTALL_DIR}/data"
  chmod 700 "${INSTALL_DIR}/data" 2>/dev/null || true
  # Container runs as non-root UID 10001 (muse)
  if [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
    run_root chown -R 10001:10001 "${INSTALL_DIR}/data" 2>/dev/null || true
  else
    warn "未检测到 root/sudo，无法将 data/ 所有者改为 UID 10001，已放宽目录权限以便容器写入。"
    chmod -R a+rwX "${INSTALL_DIR}/data" 2>/dev/null || true
  fi
  ok "已写入 ${INSTALL_DIR}/.env 并初始化数据目录"
}

start_services() {
  cd "$INSTALL_DIR"
  if [ "$BUILD_LOCAL" -eq 1 ]; then
    info "正在本地构建镜像 (INSTALL_FFMPEG=${USE_FFMPEG})..."
    "${DOCKER_CMD[@]}" compose build --build-arg "INSTALL_FFMPEG=${USE_FFMPEG}"
  else
    info "正在拉取镜像 ghcr.io/$(printf "%s" "$REPO" | tr '[:upper:]' '[:lower:]'):${IMAGE_TAG} ..."
    "${DOCKER_CMD[@]}" compose pull
  fi

  info "正在启动 MuseConnect 服务..."
  "${DOCKER_CMD[@]}" compose up -d

  if command -v curl >/dev/null 2>&1; then
    info "等待服务就绪 (http://127.0.0.1:${HOST_PORT}/healthz)..."
    local i=0
    while [ "$i" -lt 45 ]; do
      if curl --noproxy '*' -fsS "http://127.0.0.1:${HOST_PORT}/healthz" >/dev/null 2>&1; then
        ok "MuseConnect 健康检查通过"
        return 0
      fi
      sleep 1
      i=$((i + 1))
    done
    warn "等待超时，请执行 docker compose logs -f muse-connect 查看启动日志。"
  fi
}

print_summary() {
  local host_ip=""
  if command -v hostname >/dev/null 2>&1; then
    host_ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  fi
  printf "\n"
  printf "%b============================================================%b\n" "${C_GREEN}${C_BOLD}" "${C_RESET}"
  printf "%bMuseConnect 部署完成%b\n" "${C_GREEN}${C_BOLD}" "${C_RESET}"
  printf "%b============================================================%b\n" "${C_GREEN}${C_BOLD}" "${C_RESET}"
  printf "安装目录:       %s\n" "${INSTALL_DIR}"
  printf "镜像标签:       %s (FFmpeg: %s)\n" "${IMAGE_TAG}" "${USE_FFMPEG}"
  printf "本机访问地址:   http://127.0.0.1:%s\n" "${HOST_PORT}"
  if [ -n "$host_ip" ]; then
    printf "局域网地址:     http://%s:%s\n" "${host_ip}" "${HOST_PORT}"
  fi
  printf "管理员 Token:   %s\n" "${ADMIN_TOKEN}"
  printf "\n"
  if [ "$USE_BROWSER" = "true" ]; then
    if [ "$ALLOW_REMOTE_HTTP" = "true" ]; then
      printf "跨电脑网页登录: 已启用无头浏览器，允许受信任局域网 HTTP 直接登录。\n"
    else
      printf "跨电脑网页登录: 已启用无头浏览器，推荐通过 HTTPS 反向代理访问，或通过 SSH 端口转发：\n"
      printf "                ssh -N -L %s:127.0.0.1:%s user@服务器IP\n" "${HOST_PORT}" "${HOST_PORT}"
    fi
  else
    printf "账号登录方式:   已禁用 muse-browser，请在控制台「账号管理」使用手动导入 Cookie。\n"
  fi
  printf "\n"
  printf "常用运维命令:\n"
  printf "  cd %s\n" "${INSTALL_DIR}"
  printf "  docker compose logs -f muse-connect\n"
  printf "  docker compose restart\n"
  printf "  docker compose pull && docker compose up -d\n"
  printf "\n"
}

main() {
  parse_args "$@"
  if [ "$(uname -s)" != "Linux" ] && [ "$DRY_RUN" -ne 1 ]; then
    warn "当前系统为 $(uname -s)，此脚本主要面向 Linux 服务器 Docker Compose 部署。"
  fi
  detect_sudo
  collect_options
  if [ "$DRY_RUN" -ne 1 ]; then
    ensure_docker
  fi
  prepare_files
  if [ "$DRY_RUN" -eq 1 ]; then
    ok "Dry-run 完成，未拉取镜像或启动容器"
  else
    start_services
  fi
  print_summary
}

main "$@"
