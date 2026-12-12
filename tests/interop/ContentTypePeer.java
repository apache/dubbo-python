/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * contributor license agreements. See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The ASF licenses this file to You under the Apache License, Version 2.0
 * (the "License"); you may not use this file except in compliance with
 * the License. You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import java.util.List;
import java.util.Map;
import org.apache.dubbo.config.ApplicationConfig;
import org.apache.dubbo.config.ReferenceConfig;
import org.apache.dubbo.config.RegistryConfig;
import org.apache.dubbo.config.bootstrap.DubboBootstrap;
import org.apache.dubbo.js.interop.LegacyService;
import org.apache.dubbo.js.interop.Payload;
import org.apache.dubbo.js.interop.TripleInterop;

public class ContentTypePeer {
    public static void main(String[] args) {
        var app = new ApplicationConfig("java-to-python");
        app.setQosEnable(false);
        app.setEnableFileCache(false);
        var bootstrap = DubboBootstrap.getInstance().application(app).registry(new RegistryConfig("N/A"));
        var reference = new ReferenceConfig<>();
        boolean idl = args[1].equals("idl");
        String type = args[2];
        reference.setInterface(idl ? TripleInterop.class : LegacyService.class);
        reference.setUrl("tri://[::1]:" + args[0]);
        reference.setGroup("interop");
        reference.setVersion("2.1.0");
        reference.setTimeout(5000);
        reference.setRetries(0);
        reference.setContentType(type);
        reference.setParameters(Map.of("tri.http-version", args[3]));
        bootstrap.reference(reference).start();
        try {
            long count = 9007199254740993L;
            if (idl) {
                var request = Payload.newBuilder().setText("互通").setCount(count).build();
                var reply = ((TripleInterop) reference.get()).unary(request);
                if (!reply.equals(request.toBuilder().setText("java:互通").build())) {
                    throw new AssertionError(reply);
                }
            } else {
                var client = (LegacyService) reference.get();
                if (!"Ada:3".equals(client.describe("Ada", 3))) {
                    throw new AssertionError(type);
                }
                if (type.endsWith("json")) {
                    var list = List.of("a", "b");
                    if (count != client.echoLong(count) || !list.equals(client.echoList(list))) {
                        throw new AssertionError(type);
                    }
                    client.ping();
                }
            }
            System.out.println("OK " + String.join(" ", args));
        } finally {
            bootstrap.stop();
        }
    }
}
