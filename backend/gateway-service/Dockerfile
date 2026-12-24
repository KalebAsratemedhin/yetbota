# Multi-stage image for gateway-service (Render / GHCR).
FROM golang:1.25-alpine AS build
WORKDIR /src

COPY go.mod go.sum ./
RUN go mod download

COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/gateway-service ./cmd/

FROM alpine:3.21
RUN apk add --no-cache ca-certificates tzdata \
  && adduser -D -H -u 10001 appuser

WORKDIR /app
COPY --from=build /out/gateway-service /app/gateway-service
COPY config.yaml /app/config.yaml

USER appuser
EXPOSE 8080
ENV HTTP_ADDR=:8080

ENTRYPOINT ["/app/gateway-service", "-config", "/app/config.yaml"]
