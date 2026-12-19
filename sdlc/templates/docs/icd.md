# ICD-NNN: <interface>

- Interface version: vMAJOR.MINOR
- Status: Draft | Agreed | Active | Deprecated
- Last updated: YYYY-MM-DD
- Producer: <system> | Consumers: <systems>

## 1. Overview

What the interface is for and the boundary it defines. Synchronous or asynchronous; request and response,
event, batch, or streaming.

## 2. Transport and protocol

Mechanism (REST over HTTPS, gRPC, message broker topic, file drop), addressing per environment, content
type, expected size and throughput.

## 3. Schema

The authoritative schema (OpenAPI, JSON Schema, Protobuf, Avro), embedded or linked to its versioned
source, with a representative example.

## 4. Data dictionary

| Field | Type | Required | Description and constraints |
| --- | --- | --- | --- |

Units, formats, enumerations, and PII classification.

## 5. Errors

Error codes and categories, their meaning, the consumer's expected response, retry semantics,
idempotency keys, timeouts, and partial failure behavior.

## 6. Versioning and compatibility

What counts as breaking, the deprecation policy, and how producer and consumers coordinate a change.

## 7. Non-functional contract

Latency and throughput targets, availability, rate limits, ordering and delivery guarantees, retention.

## 8. Security

Authentication and authorization at the boundary, encryption in transit, allowed networks, audit.

## 9. Observability

Correlation and trace propagation across the boundary, and the metrics that prove the contract is healthy.
