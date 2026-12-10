# ── Memex 자동 배포 (메타데이터 memex-app·비밀값이 바뀌면 설치 · 기존 내용 그대로) ──
(
  set +e
  MX_MD=http://metadata.google.internal/computeMetadata/v1/instance/attributes
  mxget(){ curl -fs -H 'Metadata-Flavor: Google' "$MX_MD/$1"; }
  APP_B64="$(mxget memex-app)"
  if [ -n "$APP_B64" ]; then
    H="$( { printf %s "$APP_B64"; for k in memex-tg memex-gemini memex-google-id memex-google-secret; do mxget $k; echo; done; } | sha256sum | cut -c1-16)"
    if [ "$(cat /var/lib/memex-deployed 2>/dev/null)" != "$H" ]; then
      echo "MEMEX_DEPLOY_START $H"
      mkdir -p /opt/memex && rm -rf /opt/memex/app /opt/memex/deploy
      printf %s "$APP_B64" | base64 -d | tar -xz -C /opt/memex
      bash /opt/memex/deploy/install.sh > /var/log/memex-install.log 2>&1
      grep '^MEMEX_' /var/log/memex-install.log
      systemctl is-active --quiet memex && echo "$H" > /var/lib/memex-deployed && echo "MEMEX_DEPLOY_DONE $H" || echo "MEMEX_DEPLOY_FAIL"
    else
      echo "MEMEX_DEPLOY_SKIP $H"
      bash /opt/memex/deploy/install.sh --caddy 2>&1 | grep '^MEMEX_'
    fi
  fi
)
