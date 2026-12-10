import {describe, expect, it} from 'vitest'

import {responseSamples} from './openapi_response_samples'

describe('OpenAPI response sample generation', () => {
  it('uses the response contract for full, omitted, null, union, pattern, and half-hour samples', () => {
    const document = {
      components: {schemas: {Base: {
        type: 'object', required: ['date', 'hours'],
        properties: {
          date: {type: 'string', format: 'date'},
          hours: {type: 'number', multipleOf: 0.5, minimum: 1, maximum: 2},
        },
      }}},
    }
    const input = {
      allOf: [{$ref: '#/components/schemas/Base'}, {
        type: 'object', required: ['kind'],
        properties: {
          kind: {
            discriminator: {propertyName: 'mode'},
            oneOf: [
              {type: 'object', required: ['mode'], properties: {mode: {const: 'draft'}}},
              {type: 'object', required: ['mode', 'at'], properties: {
                mode: {const: 'confirmed'}, at: {type: 'string', format: 'date-time'},
              }},
            ],
          },
          checksum: {type: 'string', pattern: '^[0-9a-f]{64}$'},
          note: {anyOf: [{type: 'string', minLength: 1}, {type: 'null'}]},
        },
      }],
    }
    const samples = responseSamples(document, input)
    expect(responseSamples(document, input)).toEqual(samples)
    expect(samples[0].value).toEqual({
      date: '2026-01-15', hours: 1.5, kind: {mode: 'draft'}, checksum: 'a'.repeat(64), note: 'sample',
    })
    const values = samples.map(sample => sample.value)
    expect(values).toContainEqual(expect.objectContaining({note: null}))
    expect(values).toContainEqual(expect.objectContaining({kind: {mode: 'confirmed', at: '2026-01-15T12:00:00Z'}}))
    expect(values).toContainEqual({date: '2026-01-15', hours: 1.5, kind: {mode: 'draft'}})
    expect(values).toContainEqual(expect.objectContaining({hours: 2}))
  })

  it('lifts tuple and nullable item variants into a complete response', () => {
    const samples = responseSamples({}, {
      type: 'array', minItems: 3, maxItems: 3,
      prefixItems: [{type: 'integer', minimum: 2}, {enum: ['A', 'B']}],
      items: {type: 'string', nullable: true},
    }).map(sample => sample.value)
    expect(samples).toContainEqual([2, 'A', 'sample'])
    expect(samples).toContainEqual([2, 'B', 'sample'])
    expect(samples).toContainEqual([2, 'A', null])
    expect(samples.every(value => Array.isArray(value) && value.length === 3)).toBe(true)
  })

  it('samples declared dictionary keys without inventing forbidden keys', () => {
    const samples = responseSamples({}, {
      type: 'object', propertyNames: {enum: ['RS', 'RT']},
      additionalProperties: {type: 'integer', minimum: 1},
    }).map(sample => sample.value)
    expect(samples[0]).toEqual({RS: 1, RT: 1})
    expect(samples).toContainEqual({RS: 1})
    expect(samples).toContainEqual({})
  })

  it('fails explicitly on missing references, invalid schema, or unsupported constraints', () => {
    expect(() => responseSamples({}, {$ref: '#/components/schemas/Missing'})).toThrow(/missing reference/)
    expect(() => responseSamples({}, undefined)).toThrow(/expected an OpenAPI schema object/)
    expect(() => responseSamples({}, {anyOf: []})).toThrow(/empty anyOf/)
    expect(() => responseSamples({}, {type: 'string', minLength: 8, maxLength: 1})).toThrow(/length bounds/)
    expect(() => responseSamples({}, {type: 'number', multipleOf: 0})).toThrow(/must be positive/)
    expect(() => responseSamples({}, {type: 'string', not: {const: 'sample'}})).toThrow(/unsupported keyword not/)
  })
})
