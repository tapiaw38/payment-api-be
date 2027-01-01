# Cobro en dólares con Polar

**Estado:** propuesta para revisión · **Alcance:** sumar Polar como segundo gateway, al lado de Mercado Pago, para cobrar suscripciones y pagos únicos en USD a quien paga desde el exterior · **Origen:** decisiones D21, D22 y D23 del [spec de sync y mobile de Dotnote](https://github.com/tapiaw38/dotnote/blob/docs/spec-sync-nube-mobile/design/sync-mobile/spec.md) (PR #27 de `tapiaw38/dotnote`).

Rama base: `develop` (dc75a98), porque `main` está atrasada respecto de los planes, el checkout alojado, los pagos únicos con Checkout Pro y el derecho vigente por persona.

## Contexto

`payment-api-be` cobra hoy solo con Mercado Pago:

- Planes por tenant (`plans.gateway`, `plans.gateway_plan_id`, `plans.currency`, por defecto ARS).
- Suscripciones con preapproval, checkout alojado (`POST /subscriptions/subscriptions/hosted`), cambio de plan, pausa, reanudación y cancelación.
- Pagos únicos con Checkout Pro (`POST /payments/preferences`).
- Derecho vigente por persona (`GET /subscriptions/subscriptions/user/{user_id}/entitlement`), con el `metadata` del plan.
- Webhook firmado de Mercado Pago (`POST /webhooks/mercadopago`) con registro idempotente en `webhook_events`.
- Separación por tenant según la API key (`PAYMENTS_API_KEYS`).

Mercado Pago cobra en pesos y no sirve para quien paga desde afuera de Argentina. Stripe no abre cuentas a empresas de Argentina. Polar actúa como merchant of record: cobra a su nombre, se ocupa de los impuestos de cada país y paga a residentes y empresas de Argentina.

## Objetivos

- Cobrar en USD suscripciones (Dotnote Cloud Sync, Dotnote AI y el combo) y pagos únicos (recargas de Dotnote AI) con Polar.
- Que el producto que llama (por ejemplo Dotnote Core) use la misma API que hoy y solo diga qué gateway quiere; el derecho vigente sale igual, venga de Mercado Pago o de Polar.
- Avisar al producto cada vez que cambia una suscripción o se paga un pago único, con cualquiera de los dos gateways.

## Fuera de alcance

- Cobrar en monedas que no sean ARS (Mercado Pago) y USD (Polar).
- Medios de pago guardados con Polar: el checkout de Polar guarda la tarjeta de su lado.
- Facturación e impuestos: los resuelve Polar como merchant of record.
- Cambiar el flujo actual de Mercado Pago.

## Decisiones tomadas

| # | Decisión | Motivo |
|---|---|---|
| G1 | Polar es un gateway más en `src/gateways/polar`, con la misma forma que `src/gateways/mercadopago` (cliente, modelos, servicio de suscripciones, servicio de pagos, excepciones). | Un solo servicio de pagos con varios gateways. |
| G2 | Cada plan sigue teniendo un solo gateway y una sola moneda. Un producto con precio en pesos y en dólares tiene dos planes por oferta: uno `mercadopago` en ARS y otro `polar` en USD, unidos por el mismo `metadata` (por ejemplo `{"entitlements": ["sync"], "offer": "sync"}`). | No cambia el modelo actual de `plans`, y el derecho vigente ya devuelve el `metadata`. |
| G3 | En Polar, cada plan apunta a un producto recurrente de Polar (`gateway_plan_id` = ID del producto). Cada pago único apunta a un producto de pago único. | Polar cobra productos, no montos sueltos. |
| G4 | La suscripción con Polar se abre siempre con checkout alojado: el servicio crea una sesión de checkout y devuelve su URL, como `init_point` en Mercado Pago. | Mismo flujo para el producto y sin datos de tarjeta en nuestros servidores. |
| G5 | `external_customer_id` de Polar es el `user_id` que manda el producto (el ID de `auth-api-be`), y el `metadata` de la sesión lleva `tenant`, `user_id`, `plan_id` o `external_reference`. | Así cada webhook se asocia a la persona y al tenant sin buscar por email. |
| G6 | El estado de la suscripción y el derecho vigente salen de los webhooks de Polar, no de la redirección al `success_url`. | La redirección no prueba el cobro. |
| G7 | El producto elige el gateway en cada pedido (`gateway: "mercadopago" | "polar"`); si no lo manda, queda `mercadopago`. | Los productos actuales no cambian. Cómo lo elige cada producto queda del lado del producto (ver P2). |
| G8 | El aviso al producto es un webhook saliente firmado, configurable por tenant, igual para los dos gateways. | Dotnote Core necesita saber de altas, renovaciones, atrasos, bajas y recargas pagadas (C2 del spec de Dotnote). |

## Preguntas abiertas

| # | Pregunta | Recomendación |
|---|---|---|
| P1 | Comisiones de Polar y precio final en USD de cada plan y recarga. | Revisar la tabla de precios de Polar antes de crear los productos; los precios de Dotnote (USD 4, USD 4, USD 7 y recargas de 2, 5 y 10) son orientativos. |
| P2 | Cómo se elige el gateway. | Por el país que indica la persona en el panel del producto. No hace falta nada en `payment-api-be` más allá de G7. |
| P3 | Cambio de plan con Polar (de Sync a combo, por ejemplo). | Usar la actualización de suscripción de Polar con prorrateo; si complica la primera versión, cancelar al fin del período y abrir un checkout nuevo. |
| P4 | Pausa con Polar. | Polar no tiene pausa como Mercado Pago; devolver `409` con un código claro y ofrecer cancelar al fin del período. |
| P5 | Versión de la API de Polar. | Fijar la versión `2027-01` que muestra la documentación al 1 de enero de 2027, y probar todo primero contra el sandbox. |

## Requisitos y criterios de aceptación

### R1. Configuración

- Variables nuevas: `POLAR_ACCESS_TOKEN` (organization access token), `POLAR_WEBHOOK_SECRET`, `POLAR_SERVER` (`production` o `sandbox`) y `POLAR_SUCCESS_URL` por defecto.
- `POLAR_SERVER=sandbox` usa `https://sandbox-api.polar.sh`; `production` usa `https://api.polar.sh`.
- Sin `POLAR_WEBHOOK_SECRET`, el webhook de Polar rechaza todo, como hoy el de Mercado Pago sin su secreto.
- `public_keys_by_gateway` no suma nada para Polar: el checkout es alojado y no hay clave pública.
- **Aceptación:** con las variables vacías, el servicio arranca, Mercado Pago funciona igual y cualquier pedido con `gateway: "polar"` responde `503` con código `polar_not_configured`.

### R2. Planes en USD

- `POST /subscriptions/plans` acepta `gateway: "polar"`, `currency: "USD"` y `gateway_plan_id` con el ID del producto de Polar. Crear el producto en Polar se hace en su panel; el servicio solo guarda la referencia y valida que exista.
- Un plan `polar` en otra moneda que no sea USD se rechaza con `400`.
- `GET /subscriptions/plans` devuelve los de los dos gateways, filtrables por `gateway`.
- **Aceptación:** test que crea un plan `polar` en USD con un producto existente del sandbox (mockeado), rechaza uno en ARS y lista los dos gateways del tenant.

### R3. Suscripción con checkout alojado

- `POST /subscriptions/subscriptions/hosted` con un plan `polar` crea la suscripción local en `pending`, abre una sesión con `POST /v1/checkouts/` (producto del plan, `external_customer_id`, `customer_email`, `success_url`, `metadata` de G5) y devuelve la URL de la sesión en `init_point`.
- `gateway_subscription_id` queda vacío hasta que llega el webhook de alta.
- La regla actual de una sola suscripción viva por persona y tenant vale para los dos gateways.
- **Aceptación:** test con el cliente de Polar mockeado: devuelve la URL, guarda la suscripción en `pending` con `gateway = "polar"` y rechaza una segunda suscripción viva.

### R4. Pago único en USD (recargas)

- `POST /payments/preferences` acepta `gateway: "polar"` con un producto de pago único. Abre una sesión de checkout y devuelve su URL con el mismo esquema de respuesta.
- El pago local queda en `pending` con `currency = "USD"` y `external_reference`, y pasa a `approved` solo con el webhook `order.paid` de una orden con `billing_reason = "purchase"`.
- La regla actual de un solo pago vivo por `external_reference` vale igual.
- **Aceptación:** test de la sesión creada y del paso a `approved` con un `order.paid` firmado.

### R5. Webhook de Polar

- `POST /webhooks/polar` verifica la firma con `POLAR_WEBHOOK_SECRET` (Polar firma con el estándar Standard Webhooks: encabezados `webhook-id`, `webhook-timestamp` y `webhook-signature`; a confirmar contra su documentación al implementar) y rechaza firmas inválidas o vencidas.
- Cada entrega se guarda en `webhook_events` con `gateway = "polar"` y `gateway_event_id` = `webhook-id`, así los reintentos son idempotentes.
- Eventos que se procesan:

| Evento | Efecto |
|---|---|
| `subscription.created`, `subscription.active` | Une la suscripción local (por `metadata`) con el ID de Polar y la pasa a `authorized` con su período. |
| `subscription.updated` | Actualiza período, plan y `cancel_at_period_end`. |
| `subscription.canceled` | Marca `cancel_at_period_end`; el acceso sigue hasta el fin del período. |
| `subscription.uncanceled` | Saca `cancel_at_period_end`. |
| `subscription.revoked` | Termina el acceso ya (`cancelled`). |
| `order.paid` | Con `billing_reason` `subscription_create` o `subscription_cycle`: registra el cobro del período. Con `purchase`: aprueba el pago único. |

- Eventos desconocidos se guardan y se responden con `200` sin efecto.
- **Aceptación:** tests con cuerpos firmados para cada evento de la tabla, un reintento del mismo `webhook-id` sin doble efecto, y una firma inválida rechazada con `401`.

### R6. Derecho vigente igual para los dos gateways

- `GET /subscriptions/subscriptions/user/{user_id}/entitlement` devuelve el mismo esquema para una suscripción de Polar: `active`, `status`, `access_until` y el `metadata` del plan.
- **Aceptación:** test con una suscripción `polar` activa, cancelada al fin del período y revocada.

### R7. Cancelación

- `POST /subscriptions/subscriptions/{id}/cancel` con una suscripción `polar` la cancela al fin del período en Polar; el estado final llega por webhook.
- Pausa y reanudación responden `409` con código `pause_not_supported` (P4).
- **Aceptación:** test con el cliente mockeado.

### R8. Aviso al producto

- Variable `TENANT_WEBHOOKS` con la URL de cada tenant (`dotnote:https://...`) y `TENANT_WEBHOOK_SECRET` para firmar con HMAC-SHA256 en el encabezado `X-Payments-Signature`.
- Se avisa en cada cambio de estado de una suscripción (alta, renovación, atraso, cancelación al fin del período, baja) y en cada pago único aprobado, con los dos gateways. El cuerpo lleva `event`, `tenant`, `user_id`, `gateway`, `subscription_id` o `payment_id`, `plan_id`, `status`, `access_until`, `external_reference` y el `metadata` del plan.
- Reintentos con espera creciente si el producto no responde `2xx`, usando la cola o los jobs que ya existen en `src/jobs`.
- **Aceptación:** test que recibe un webhook de Polar y uno de Mercado Pago y verifica el aviso firmado a la URL del tenant, y un reintento ante un `500`.

### R9. Seguridad

- El token de Polar y los secretos nunca aparecen en logs ni en respuestas.
- La URL de retorno (`success_url`) sale de la configuración o de una lista permitida por tenant, nunca de lo que manda el navegador, igual que `MP_SUBSCRIPTION_WEBHOOK_URL` hoy.
- **Aceptación:** test que rechaza un `success_url` fuera de la lista.

## Orden de trabajo

1. Configuración, cliente de Polar (`src/gateways/polar`) y sus errores.
2. Planes en USD y checkout de suscripción.
3. Webhook de Polar con idempotencia.
4. Pago único para recargas.
5. Cancelación y derecho vigente.
6. Aviso saliente al producto (sirve también para Mercado Pago).
7. Tenant `dotnote` con sus planes en los dos gateways y prueba de punta a punta contra el sandbox de Polar.

## Riesgos

- **Comisiones de Polar** más altas que las de un procesador directo; hay que confirmarlas antes de fijar precios (P1).
- **Cambio de plan y pausa** no se comportan igual que en Mercado Pago (P3, P4): el producto tiene que mostrar opciones distintas según el gateway.
- **Versión de la API de Polar:** la documentación está versionada (`2027-01`); fijarla y revisar el changelog antes de subir de versión.

Fuentes, consultadas el 1 de enero de 2027: [Create Checkout Session](https://polar.sh/docs/api-reference/2027-01/checkouts/create-checkout-session), [order.paid](https://polar.sh/docs/api-reference/webhooks/order.paid), [subscription.active](https://docs.polar.sh/api-reference/webhooks/subscription.active), [External IDs](https://polar.sh/docs/integrate/external-ids).
