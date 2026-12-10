type Schema = Record<string, unknown>
type Sample = {label: string; value: unknown}

const MAX_SAMPLES = 4096
const MAX_COLLECTION_SIZE = 128
const annotation = new Set(['title', 'description', 'default', 'examples', 'example', '$comment', 'deprecated', 'readOnly', 'writeOnly', 'contentMediaType', 'contentEncoding', 'discriminator', 'xml', 'externalDocs'])
const supported = new Set(['$ref', 'allOf', 'anyOf', 'oneOf', 'nullable', 'enum', 'const', 'type', 'properties', 'required', 'additionalProperties', 'propertyNames', 'items', 'prefixItems', 'minItems', 'maxItems', 'uniqueItems', 'minProperties', 'maxProperties', 'format', 'pattern', 'minLength', 'maxLength', 'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf'])

function record(value: unknown, path: string): Schema {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`${path}: expected an OpenAPI schema object`)
  }
  return value as Schema
}

function array(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) throw new Error(`${path}: expected an array`)
  return value
}

function number(value: unknown, fallback: number, path: string): number {
  if (value === undefined) return fallback
  if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error(`${path}: expected a finite number`)
  return value
}

function count(value: unknown, fallback: number, path: string): number {
  const result = number(value, fallback, path)
  if (!Number.isSafeInteger(result) || result < 0) throw new Error(`${path}: expected a nonnegative integer`)
  return result
}

function localReference(document: unknown, ref: string, path: string): unknown {
  if (!ref.startsWith('#/')) throw new Error(`${path}: unsupported reference ${ref}`)
  return decodeURIComponent(ref.slice(2)).split('/').reduce<unknown>((cursor, key) => {
    const name = key.replaceAll('~1', '/').replaceAll('~0', '~')
    const container = record(cursor, path)
    if (!Object.hasOwn(container, name)) throw new Error(`${path}: missing reference ${ref}`)
    return container[name]
  }, document)
}

// Object intersections retain every required property. Other repeated constraints
// are deliberately not overwritten: unsupported intersections fail explicitly.
function intersect(left: Schema, right: Schema, path: string): Schema {
  const joined = {...left, ...right}
  for (const key of Object.keys(left)) {
    if (!Object.hasOwn(right, key) || annotation.has(key) || JSON.stringify(left[key]) === JSON.stringify(right[key])) continue
    if (key === 'properties') {
      const a = record(left[key], path)
      const b = record(right[key], path)
      joined[key] = {...a, ...b}
      for (const name of Object.keys(a)) {
        if (Object.hasOwn(b, name)) (joined[key] as Schema)[name] = {allOf: [a[name], b[name]]}
      }
    } else if (key === 'required') {
      joined[key] = [...new Set([...array(left[key], path), ...array(right[key], path)])]
    } else if (['minimum', 'exclusiveMinimum', 'minLength', 'minItems', 'minProperties'].includes(key)) {
      joined[key] = Math.max(number(left[key], NaN, path), number(right[key], NaN, path))
    } else if (['maximum', 'exclusiveMaximum', 'maxLength', 'maxItems', 'maxProperties'].includes(key)) {
      joined[key] = Math.min(number(left[key], NaN, path), number(right[key], NaN, path))
    } else {
      throw new Error(`${path}: unsupported intersecting ${key} constraints`)
    }
  }
  return joined
}

function numeric(schema: Schema, integer: boolean, path: string): unknown[] {
  const floor = number(schema.minimum, -Infinity, path)
  const ceiling = number(schema.maximum, Infinity, path)
  const above = schema.exclusiveMinimum === true ? floor :
    number(schema.exclusiveMinimum === false ? undefined : schema.exclusiveMinimum, -Infinity, path)
  const below = schema.exclusiveMaximum === true ? ceiling :
    number(schema.exclusiveMaximum === false ? undefined : schema.exclusiveMaximum, Infinity, path)
  const step = number(schema.multipleOf, 1, path)
  if (step <= 0) throw new Error(`${path}: multipleOf must be positive`)
  const quantum = schema.multipleOf === undefined && !integer ? 0.5 : step
  const lower = Math.max(Math.ceil(floor / quantum), Math.floor(above / quantum) + 1)
  const upper = Math.min(Math.floor(ceiling / quantum), Math.ceil(below / quantum) - 1)
  const clamp = (n: number) => Math.max(lower, Math.min(upper, n))
  const value = (n: number) => Number((n * quantum).toPrecision(15))
  const indices = [clamp(0), clamp(1), clamp(3), lower, lower + 1, upper, upper - 1]
  const valid = (x: number) => Number.isFinite(x) && x >= floor && x <= ceiling && x > above && x < below && (!integer || Number.isSafeInteger(x))
  const values = [...new Set([...indices.map(value), ...(schema.multipleOf === undefined ? [floor, ceiling, (Math.max(above, floor) + Math.min(below, ceiling)) / 2] : [])].filter(valid))]
  if (!values.length) throw new Error(`${path}: could not generate a legal numeric sample`)
  // The all-fields sample must itself exercise fractions when the producer allows them.
  return schema.multipleOf === 0.5 && !integer
    ? [...values.filter(x => !Number.isInteger(x)), ...values.filter(Number.isInteger)]
    : values
}

const formats: Record<string, string> = {
  date: '2026-01-15', 'date-time': '2026-01-15T12:00:00Z', time: '12:00:00Z',
  uuid: '550e8400-e29b-41d4-a716-446655440000', uri: 'https://example.test/',
  email: 'sample@example.test', hostname: 'example.test', ipv4: '192.0.2.1',
  ipv6: '2001:db8::1', duration: 'P1D', byte: 'YQ==', binary: 'sample',
}

// Deterministic constructive subset. The actual regex is always checked; syntax
// that these witnesses cannot satisfy fails instead of producing a fake fixture.
function regexWitness(pattern: string, minimum: number): string {
  let result = ''
  const source = pattern.replace(/^\^|\$$/g, '')
  const token = /(\[(?:\\.|[^\]])+\]|\\[dws]|\\.|[^()[\]{}^$*+?|])(?:\{(\d+)(?:,\d*)?\}|([+*?]))?/gy
  let offset = 0
  while (offset < source.length) {
    const match = token.exec(source)
    if (!match) return ''
    offset = token.lastIndex
    const atom = match[1]
    const character = atom.startsWith('[')
      ? ['a', 'A', '0', '1', '-', '_', ' ', '中', ...atom.slice(1, -1)].find(ch => new RegExp(atom, 'u').test(ch)) ?? ''
      : atom === '\\d' ? '0' : atom === '\\w' || atom === '.' ? 'a' : atom === '\\s' ? ' ' : atom.replace(/^\\/, '')
    const length = match[2] ? Number(match[2]) : match[3] === '+' || match[3] === '*' ? Math.max(1, minimum - result.length) : 1
    if (length > 4096) return ''
    result += character.repeat(length)
  }
  return result
}

function stringValue(schema: Schema, path: string): string {
  const min = count(schema.minLength, 0, path)
  const max = count(schema.maxLength, Number.MAX_SAFE_INTEGER, path)
  if (min > 4096 || min > max) throw new Error(`${path}: unrepresentable string length bounds`)
  const format = schema.format
  if (format !== undefined && (typeof format !== 'string' || !Object.hasOwn(formats, format))) {
    throw new Error(`${path}: unsupported string format ${String(format)}`)
  }
  const pattern = schema.pattern
  if (pattern !== undefined && typeof pattern !== 'string') throw new Error(`${path}: malformed pattern`)
  const regex = typeof pattern === 'string' ? new RegExp(pattern, 'u') : undefined
  const lengths = [...new Set([Math.min(max, Math.max(min, 1)), min, ...[2, 4, 5, 6, 7, 8, 10, 16, 32, 36, 64].filter(n => n >= min && n <= max)])]
  const candidates = typeof format === 'string' ? [formats[format]] : [
    schema.default, schema.example, ...(Array.isArray(schema.examples) ? schema.examples : []),
    typeof pattern === 'string' ? regexWitness(pattern, min) : 'sample',
    formats.date, formats['date-time'], '#aabbcc', ...(typeof pattern === 'string' ? pattern.match(/[A-Za-z][A-Za-z_]+/g) ?? [] : []), '2026-01', '1.5', '09:00', '+886912345678', ...lengths.flatMap(n => ['a', '0', '1', 'A', '2', '中'].map(ch => ch.repeat(n))),
  ]
  const valid = candidates.find((candidate): candidate is string =>
    typeof candidate === 'string' && [...candidate].length >= min && [...candidate].length <= max &&
    (regex?.test(candidate) ?? true))
  if (valid === undefined) throw new Error(`${path}: cannot satisfy string pattern/format ${String(pattern ?? format)}`)
  return valid
}

export function responseSamples(document: unknown, schema: unknown): ReadonlyArray<Sample> {
  function generate(raw: unknown, path: string, refs: readonly string[] = []): Sample[] {
    const samples = generateUnchecked(raw, path, refs)
    const seen = new Set<string>()
    const unique = samples.filter(sample => {
      const key = JSON.stringify(sample.value)
      if (seen.has(key)) return false
      seen.add(key)
      return true
    })
    if (!unique.length || unique.length > MAX_SAMPLES) throw new Error(`${path}: sample coverage is empty or exceeds ${MAX_SAMPLES}`)
    return unique
  }

  function generateUnchecked(raw: unknown, path: string, refs: readonly string[]): Sample[] {
    const labels = (values: unknown[], label = path): Sample[] =>
      values.map((value, index) => ({value, label: index === 0 ? label : `${label}#${index + 1}`}))
    const obj = raw === true ? {} : record(raw, path)
    for (const key of Object.keys(obj)) {
      if (!supported.has(key) && !annotation.has(key) && !key.startsWith('x-')) throw new Error(`${path}: unsupported keyword ${key}`)
    }
    const {$ref, allOf, anyOf, oneOf, nullable, ...rest} = obj
    if (nullable !== undefined && typeof nullable !== 'boolean') throw new Error(`${path}: malformed nullable`)
    const nullVariant = nullable === true ? labels([null], `${path}:null`) : []
    if ($ref !== undefined) {
      if (typeof $ref !== 'string' || refs.includes($ref)) throw new Error(`${path}: invalid or recursive ref ${String($ref)}`)
      const target = localReference(document, $ref, path)
      const siblings = Object.fromEntries(Object.entries(obj).filter(([key]) => key !== '$ref' && !annotation.has(key)))
      return generate(Object.keys(siblings).length ? {allOf: [target, siblings]} : target, path, [...refs, $ref])
    }
    if (allOf !== undefined) {
      const branches = array(allOf, `${path}.allOf`)
      if (!branches.length) throw new Error(`${path}: empty allOf`)
      function resolveIntersection(value: unknown, stack: readonly string[]): Schema {
        const {allOf: nested, $ref: reference, ...part} = record(value, path)
        if (reference !== undefined) {
          if (typeof reference !== 'string' || stack.includes(reference)) throw new Error(`${path}: invalid or recursive allOf ref`)
          return intersect(resolveIntersection(localReference(document, reference, path), [...stack, reference]), part, path)
        }
        return nested === undefined ? part : array(nested, path).reduce<Schema>((acc, branch) => intersect(acc, resolveIntersection(branch, stack), path), part)
      }
      return [...generate(branches.reduce<Schema>((current, branch) => intersect(current, resolveIntersection(branch, refs), path), {...rest, ...(anyOf === undefined ? {} : {anyOf}), ...(oneOf === undefined ? {} : {oneOf})}), path, refs), ...nullVariant]
    }
    if (anyOf !== undefined || oneOf !== undefined) {
      if (anyOf !== undefined && oneOf !== undefined) throw new Error(`${path}: simultaneous anyOf and oneOf unsupported`)
      const key = oneOf === undefined ? 'anyOf' : 'oneOf'
      const branches = array(oneOf ?? anyOf, `${path}.${key}`)
      if (!branches.length) throw new Error(`${path}: empty ${key}`)
      const siblings = Object.fromEntries(Object.entries(rest).filter(([name]) => !annotation.has(name)))
      const discriminator = rest.discriminator === undefined ? undefined :
        record(rest.discriminator, `${path}.discriminator`).propertyName
      if (rest.discriminator !== undefined && typeof discriminator !== 'string') {
        throw new Error(`${path}: discriminator.propertyName is required`)
      }
      if (typeof discriminator === 'string') {
        siblings.type = 'object'
        siblings.required = [...array(siblings.required ?? [], path), discriminator]
      }
      const samples = branches.flatMap((branch, i) => generate(Object.keys(siblings).length
        ? {allOf: [branch, siblings]} : branch, `${path}.${key}[${i}]`, refs))
      return [...samples.sort((a, b) => Number(a.value === null) - Number(b.value === null)), ...nullVariant]
    }
    if (Array.isArray(rest.type)) {
      if (!rest.type.length || !rest.type.every(item => typeof item === 'string')) throw new Error(`${path}: malformed schema type union`)
      return [...[...rest.type].sort((a, b) => Number(a === 'null') - Number(b === 'null')).flatMap(type => generate({...rest, type}, `${path}:${String(type)}`, refs)), ...nullVariant]
    }
    if (Object.hasOwn(rest, 'const')) return labels([rest.const])
    if (rest.enum !== undefined) {
      const values = array(rest.enum, `${path}.enum`)
      if (!values.length) throw new Error(`${path}: empty enum`)
      return labels([...values].sort((a, b) => Number(a === null) - Number(b === null)))
    }
    const type = rest.type ?? (rest.properties !== undefined || rest.additionalProperties !== undefined ? 'object' : undefined)
    if (type === 'object') {
      const properties = Object.entries(record(rest.properties ?? {}, `${path}.properties`))
      const required = new Set(array(rest.required ?? [], `${path}.required`))
      const min = count(rest.minProperties, 0, path)
      const max = count(rest.maxProperties, Number.MAX_SAFE_INTEGER, path)
      const fields = properties.map(([key, child]) => ({key, variants: generate(child, `${path}.${key}`, refs)}))
      if ([...required].some(key => !fields.some(field => field.key === key))) throw new Error(`${path}: required property has no response schema`)
      if (fields.length > max) throw new Error(`${path}: full object conflicts with maxProperties`)
      if (rest.additionalProperties !== undefined && typeof rest.additionalProperties !== 'boolean' && !(rest.additionalProperties && typeof rest.additionalProperties === 'object' && !Array.isArray(rest.additionalProperties))) throw new Error(`${path}: malformed additionalProperties`)
      const names = rest.propertyNames === undefined ? null :
        generate(rest.propertyNames, `${path}:propertyNames`, refs).map(sample => {
          if (typeof sample.value !== 'string') throw new Error(`${path}: propertyNames must generate strings`)
          return sample.value
        })
      if (rest.additionalProperties !== false && (rest.additionalProperties !== undefined || names !== null || fields.length < min)) {
        const extras = names?.filter(name => !fields.some(field => field.key === name))
        const size = extras?.length ?? Math.max(1, min - fields.length)
        if (size > MAX_COLLECTION_SIZE || size + fields.length > max) throw new Error(`${path}: cannot sample additionalProperties`)
        for (let index = 0; index < size; index++) {
          let key = extras?.[index] ?? `sample_${index}`
          while (fields.some(field => field.key === key)) key += '_'
          fields.push({key, variants: generate(rest.additionalProperties ?? true, `${path}.${key}`, refs)})
        }
      }
      if (fields.length < min) throw new Error(`${path}: insufficient properties for minProperties`)
      const full = Object.fromEntries(fields.map(({key, variants}) => [key, variants[0].value]))
      const samples = labels([full], `${path}:full`)
      const requiredOnly = Object.fromEntries(Object.entries(full).filter(([key]) => required.has(key)))
      if (Object.keys(requiredOnly).length >= min) samples.push(...labels([requiredOnly], `${path}:required-only`))
      for (const {key, variants} of fields) {
        if (!required.has(key) && fields.length > min) samples.push(...labels([Object.fromEntries(Object.entries(full).filter(([name]) => name !== key))], `${path}.${key}:omitted`))
        for (const variant of variants.slice(1)) samples.push({label: variant.label, value: {...full, [key]: variant.value}})
      }
      return [...samples, ...nullVariant]
    }
    if (type === 'array') {
      const prefix = array(rest.prefixItems ?? [], `${path}.prefixItems`)
      const min = count(rest.minItems, 0, path)
      const max = count(rest.maxItems, rest.items === false ? prefix.length : Number.MAX_SAFE_INTEGER, path)
      const length = Math.max(min, prefix.length, max > 0 && rest.items !== false ? 1 : 0)
      if (length > max || length > MAX_COLLECTION_SIZE) throw new Error(`${path}: unrepresentable array length bounds`)
      const fields = Array.from({length}, (_, i) => generate(prefix[i] ?? rest.items ?? true, `${path}[${i}]`, refs))
      const full = fields.map(variants => variants[0].value)
      if (rest.uniqueItems === true && new Set(full.map(value => JSON.stringify(value))).size !== full.length) {
        throw new Error(`${path}: bounded uniqueItems sample requires distinct elements`)
      }
      return [...labels([full], `${path}:full`), ...labels([full.slice(0, min)], `${path}:min-items`), ...fields.flatMap((field, i) => field.slice(1).map(variant => ({label: variant.label, value: full.map((value, j) => i === j ? variant.value : value)}))), ...nullVariant]
    }
    if (type === 'string') return [...labels([stringValue(rest, path)]), ...nullVariant]
    if (type === 'integer' || type === 'number') return [...labels(numeric(rest, type === 'integer', path)), ...nullVariant]
    if (type === 'boolean') return [...labels([true, false]), ...nullVariant]
    if (type === 'null') return labels([null], `${path}:null`)
    if (type === undefined && Object.keys(rest).every(key => annotation.has(key) || key.startsWith('x-'))) return [...labels(['sample']), ...nullVariant]
    throw new Error(`${path}: unsupported schema type ${String(type)}`)
  }

  return generate(schema, '$')
}
