// Licensed to the Apache Software Foundation (ASF) under one or more
// contributor license agreements. See the NOTICE file distributed with
// this work for additional information regarding copyright ownership.
// The ASF licenses this file to You under the Apache License, Version 2.0
// (the "License"); you may not use this file except in compliance with
// the License. You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import assert from 'node:assert/strict'
import { createServer as http1 } from 'node:http'
import { createServer as http2 } from 'node:http2'
import { createPromiseClient } from '@apachedubbo/dubbo'
import {
  Http2SessionManager, createDubboTransport, createTripleTransport,
  createJavaInterfaceClient, defineJavaInterface, javaUnary, dubboNodeAdapter
} from '@apachedubbo/dubbo-node'
import { codec } from './java/codec.mjs'

const { TripleInterop } = await import(process.env.DUBBO_INTEROP_SERVICE ?? './java/target/js/interop_dubbo.js')
const [, , mode, port, h1Port] = process.argv
const scope = { serviceGroup: 'interop', serviceVersion: '2.1.0' }
const plain = ['application/json', 'application/proto', codec.contentType]
const framed = ['application/grpc+proto', 'application/grpc+json']
const contentTypes = [...framed, ...plain]
if (mode === 'provider') {
  const handler = dubboNodeAdapter({
    codecs: [codec],
    routes(router) {
      router.service(TripleInterop, {
        unary(request) {
          return { text: 'js:' + request.text, count: request.count }
        }
      }, { ...scope, contentTypes })
    }
  })
  http2(handler).listen(Number(port), '127.0.0.1')
  http1(handler).listen(Number(h1Port), '127.0.0.1')
} else {
  const baseUrl = 'http://127.0.0.1:' + port
  const session = new Http2SessionManager(baseUrl)
  const methods = defineJavaInterface('org.apache.dubbo.js.interop.LegacyService', {
    describe: javaUnary({
      method: 'describe', parameterTypes: ['java.lang.String', 'int'], returnType: 'java.lang.String'
    })
  })
  const call = { timeoutMs: 5000 }
  try {
    for (const httpVersion of ['2', '1.1']) {
      const options = { baseUrl, httpVersion, ...(httpVersion === '2' && { sessionManager: session }) }
      for (const contentType of httpVersion === '2' ? contentTypes : plain) {
        const transport = framed.includes(contentType)
          ? createTripleTransport({ ...options, contentType })
          : createDubboTransport({ ...options, contentType, codecs: [codec] })
        const client = createPromiseClient(TripleInterop, transport, scope)
        const count = 9007199254740993n
        const reply = await client.unary({ text: '互通', count }, call)
        assert.equal(reply.text, 'java:互通')
        assert.equal(reply.count, count)
        console.log('OK', 'IDL', httpVersion, contentType)
      }
      const legacy = [undefined, 'application/triple+wrapper', 'application/triple+hessian2', framed[1], plain[0]]
      for (const contentType of httpVersion === '2' ? legacy : [plain[0]]) {
        const client = createJavaInterfaceClient(methods, {
          ...options, group: 'interop', version: '2.1.0',
          ...(contentType ? { contentType } : { encoding: 'wrapper' })
        })
        assert.equal(await client.describe('Ada', 3, call), 'Ada:3')
        console.log('OK', 'Java', httpVersion, contentType ?? 'legacy')
      }
    }
  } finally {
    session.abort()
  }
}
