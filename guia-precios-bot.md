# Guía: precios del bot social (meta-webhook)

Para Federico y para Claude. Explica cómo el bot responde precios y qué hacer al agregar un cliente nuevo.
Última actualización: 01/12/2026 (meta-webhook v74).

## Dónde está todo

- Proyecto Supabase del bot: `redaqqxoeciycqgjhpbv`
- Edge Function: `meta-webhook` (`verify_jwt: false`, porque la llama Meta)
- Proyecto Impacto3d: `sdfwredxmyawvolxuifp` (tabla `planes`, solo para Impacto TV)
- La función lee la configuración de cada cliente en `socialbot_ai_settings` (`knowledge_base`, `system_prompt`, etc.)

**Regla de oro:** los precios de un cliente nuevo se cargan en la tabla `precios` del proyecto del bot (`redaqqxoeciycqgjhpbv`), NO en la base de datos del cliente. La función solo lee ese proyecto (la única excepción es `planes` de Impacto3d, ver más abajo).

## Cómo decide el bot qué precios usar

Para cada comentario o DM, la función hace esto:

1. Busca filas activas del cliente en la tabla estándar `precios` (si no existe, prueba `precos`).
2. Si no hay filas, usa la fuente propia declarada en `LEGACY_PRICE_SOURCES` en el código (hoy solo La Visual → `servicios_precios`).
3. Si no hay nada, el bot no informa precios.
4. Si la consulta falla, el bot dice que el equipo confirma los valores y no se usa ni se guarda caché.

Los precios se insertan en la base de conocimiento así:
- Si el texto de `knowledge_base` tiene el marcador `[[PRECIOS]]` (o el viejo `[[PRECIOS_LAVISUAL]]`), se reemplaza por la tabla.
- Si no tiene marcador, la tabla se anexa al final con el título «TABELA DE PREÇOS».
- Siempre se agregan reglas obligatorias: usar solo esos valores, no inventar, informar promoción con fecha límite, etc.

El resultado se guarda 1 minuto en memoria, así que los cambios tardan alrededor de 1 minuto en verse. La caché de respuestas lleva un hash de los precios: si cambia un precio, las respuestas guardadas viejas dejan de usarse.

## Agregar un cliente nuevo (pasos)

1. Crear el cliente en el panel como siempre y copiar su `client_id` (es el `id` de `socialbot_clients`).
2. Cargar sus servicios en `precios`:

```sql
insert into precios (client_id, nombre, precio, moneda, periodo, incluye, orden, activo)
values
  ('<client_id>', 'Corte de pelo', 8000, 'ARS', null, 'Incluye lavado', 1, true),
  ('<client_id>', 'Plan mensual', 150, 'USD', 'mês', null, 2, true);
```

3. En `knowledge_base` del cliente, sacar cualquier precio escrito a mano o frase del tipo «no hay precios» (si no, quedan textos contradictorios). Opcional: poner `[[PRECIOS]]` donde quieras que aparezca la tabla.
4. Probar con un comentario o DM («¿cuánto cuesta…?») y revisar la respuesta.

No hay que tocar código ni desplegar nada.

## Columnas de `precios`

| Columna | Uso |
|---|---|
| `client_id` | Obligatoria. El `id` del cliente en `socialbot_clients` |
| `nombre` | Nombre del servicio o plan |
| `precio` | Precio normal (vacío = «sob consulta») |
| `precio_max` | Si se completa, informa un rango «de X a Y» |
| `precio_promo` | Precio promocional |
| `promo_hasta` | Fecha límite de la promo (vacía = promo sin fecha). Pasada la fecha vuelve sola al precio normal |
| `moneda` | Por fila: `BRL`, `USD`, `ARS`… |
| `desde` | `true` = «a partir de» (el valor final depende del proyecto) |
| `periodo` | Ej. `mês`, `ano` (se muestra como «/ mês») |
| `incluye` | Texto de qué incluye |
| `orden` | Orden de aparición |
| `activo` | `false` = el bot no lo usa |

## Casos especiales actuales

- **La Visual MK** (`049c4783-0725-4395-9618-c577e6ef1d8c`): lee `servicios_precios` (31 servicios, sin `client_id`) por `LEGACY_PRICE_SOURCES`. Su `knowledge_base` tiene `[[PRECIOS_LAVISUAL]]` y también `[[PLANOS_IMPACTO_TV]]` (responde además los planes de Impacto TV). Si en el futuro se cargan filas de La Visual en `precios`, esas filas pasan a tener prioridad sobre `servicios_precios`.
- **Impacto TV** (`c250835c-89e6-4f09-b749-fadc2d95030a`): usa el marcador `[[PLANOS_IMPACTO_TV]]` en su `knowledge_base`. La función lee los planes activos de la tabla `planes` del proyecto Impacto3d (política de lectura pública solo para `activo = true`). Para cambiar un precio de Impacto se edita `planes` en Impacto3d, no `precios`. «Sua Tela, Seu Ponto» no tiene precio en la tabla: el bot deriva al contacto.
- **Alas Tecno** (`180ba942-4e13-461b-b8b4-268ed77ddf30`): sin precios cargados todavía. Si se cargan filas en `precios`, funciona como un cliente nuevo.

## Verificar que funciona

Qué ve el bot para un cliente (filas activas en `precios`):

```sql
select nombre, precio, moneda, promo_hasta, activo
from precios where client_id = '<client_id>' order by orden;
```

Errores de precios recientes:

```sql
select created_at, stage, detail
from socialbot_ai_debug_log
where stage like 'precios_fetch%' or stage like 'planes_fetch%'
order by created_at desc limit 20;
```

Ver qué marcadores tiene la base de conocimiento de cada cliente:

```sql
select c.name,
  (s.knowledge_base like '%[[PRECIOS]]%' or s.knowledge_base like '%[[PRECIOS_LAVISUAL]]%') as marcador_precios,
  (s.knowledge_base like '%[[PLANOS_IMPACTO_TV]]%') as marcador_planos,
  (select count(*) from precios p where p.client_id = s.client_id and p.activo) as filas_precios
from socialbot_ai_settings s join socialbot_clients c on c.id = s.client_id;
```

## Problemas típicos

- **El bot no da precios:** revisar que las filas tengan `activo = true` y el `client_id` correcto, y que la `knowledge_base` no tenga una frase tipo «no hay precios, nunca inventar valores». Las reglas de precios dicen que tienen prioridad, pero lo más limpio es sacar esa frase.
- **Sigue dando el precio viejo:** esperar 1 minuto (caché). Si es una promo, revisar `promo_hasta`.
- **Dice que el equipo confirma los valores:** hubo un error al leer precios; mirar `socialbot_ai_debug_log` (`precios_fetch_error`).
- **Un plan de Impacto no aparece:** revisar que esté `activo = true` en `planes`.
- **La tabla `precios` tiene RLS activado y sin políticas:** está bien para el bot (usa service role), pero el panel o el front no pueden leer ni escribir `precios` hasta que se agreguen políticas o una pantalla de carga. Por ahora se carga desde el SQL editor.

## Notas para Claude

- El código vigente es el desplegado: obtenerlo con `get_edge_function` (`meta-webhook`, proyecto `redaqqxoeciycqgjhpbv`). Los zips viejos en `uploads` pueden ser versiones anteriores a la v74.
- Antes de desplegar, comparar contra la versión desplegada; la función conserva `verify_jwt: false`.
- Al cambiar la `knowledge_base` de un cliente, usar `replace(...)` con un `where ... like` sobre el texto exacto, para que sea seguro de repetir.
- Mantener en el código el historial de versiones del encabezado de `index.ts`.
