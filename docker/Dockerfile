# 优化镜像: build 阶段固化 DB 类型与健康/指标端点, 运行时用 `start --optimized`
ARG KC_VERSION=26.8.4
FROM quay.io/keycloak/keycloak:${KC_VERSION}
ENV KC_DB=postgres \
    KC_HEALTH_ENABLED=true \
    KC_METRICS_ENABLED=true
RUN /opt/keycloak/bin/kc.sh build --db=postgres --health-enabled=true --metrics-enabled=true
ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
