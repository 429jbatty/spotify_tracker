#!/bin/sh
# Self-contained local Grafana with synthetic data. Run from the checkout root.
set -eu
root="$PWD/.cache/product"
mkdir -p "$root/plugins" "$root/dashboards" "$root/provisioning/datasources" "$root/provisioning/dashboards"
python3 scripts/product/demo.py "$root/report.sqlite"
cp deploy/observability/grafana/dashboards/albumary-product.json "$root/dashboards/"
cat > "$root/provisioning/datasources/product.yaml" <<EOF
apiVersion: 1
datasources:
  - name: Albumary product
    uid: albumary-product
    type: frser-sqlite-datasource
    access: proxy
    editable: false
    jsonData:
      path: '$root/report.sqlite'
      pathOptions: mode=ro
      attachLimit: 0
EOF
cat > "$root/provisioning/dashboards/product.yaml" <<EOF
apiVersion: 1
providers:
  - name: Albumary
    type: file
    options:
      path: '$root/dashboards'
EOF
cd "$root"
if [ ! -x grafana-v11.6.2/bin/grafana ]; then
  [ "$(uname -sm)" = "Darwin arm64" ] || { echo "This demo installer targets Apple Silicon Macs."; exit 1; }
  curl -fLsS https://dl.grafana.com/oss/release/grafana-11.6.2.darwin-arm64.tar.gz -o grafana.tgz
  echo '0f64aab7a117a2f5dee211c87502e815f8d94cf70b48a6ef5adfd8a689afcb86  grafana.tgz' | shasum -a 256 -c -
  tar xzf grafana.tgz
  rm grafana.tgz
fi
if [ ! -d plugins/frser-sqlite-datasource ]; then
  curl -fLsS https://grafana.com/api/plugins/frser-sqlite-datasource/versions/3.8.2/download -o plugin.zip
  echo '4c930a1c1d65a03881ad358aa4850d7dc313057868af1aaf2eb74112e52ca6da  plugin.zip' | shasum -a 256 -c -
  unzip -qo plugin.zip -d plugins
  rm plugin.zip
fi
export GF_PATHS_DATA="$root/data" GF_PATHS_PROVISIONING="$root/provisioning" GF_PATHS_PLUGINS="$root/plugins"
export GF_SERVER_HTTP_ADDR=127.0.0.1 GF_SERVER_HTTP_PORT=3317 GF_AUTH_ANONYMOUS_ENABLED=true
export GF_SECURITY_ADMIN_PASSWORD="$(openssl rand -hex 32)" GF_ANALYTICS_REPORTING_ENABLED=false
export GF_PLUGINS_PREINSTALL_DISABLED=true
export GF_ANALYTICS_CHECK_FOR_UPDATES=false GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false
echo 'http://127.0.0.1:3317/d/albumary-product/albumary-product-analytics'
exec grafana-v11.6.2/bin/grafana server --homepath "$root/grafana-v11.6.2"
