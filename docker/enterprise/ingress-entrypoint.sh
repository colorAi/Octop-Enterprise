#!/bin/sh
# Set ingress trust before starting the application or the nginx image entrypoint.
if [ -z "${OCTOP_INGRESS_PROXY_IP:-}" ]; then
    case "${OCTOP_PUBLISHED_ADDRESS:-127.0.0.1}" in
        127.0.0.1|::1|'[::1]') OCTOP_INGRESS_PROXY_IP="${OCTOP_PROXY_GATEWAY:?}" ;;
        *) OCTOP_INGRESS_PROXY_IP=127.0.0.1 ;;
    esac
fi
export OCTOP_INGRESS_PROXY_IP
export FORWARDED_ALLOW_IPS="${FORWARDED_ALLOW_IPS:-127.0.0.1,::1,${OCTOP_INGRESS_PROXY_IP}}"

exec "$@"
