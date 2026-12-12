/*
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements. See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership. The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License. You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied. See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */

package org.apache.dubbo.samples;

import java.util.Map;

import org.apache.dubbo.config.AbstractInterfaceConfig;
import org.apache.dubbo.config.ProtocolConfig;
import org.apache.dubbo.config.ReferenceConfig;
import org.apache.dubbo.config.ServiceConfig;
import org.apache.dubbo.config.bootstrap.DubboBootstrap;
import org.apache.dubbo.rpc.RpcContext;

/** Local, direct Triple calls with fixed test credentials. */
public class AuthProbe {
    private static void configure(AbstractInterfaceConfig config, String scheme) {
        config.setAuth(true);
        config.setAuthenticator(scheme);
        if ("basic".equals(scheme)) {
            config.setUsername("alice");
            config.setPassword("test-only");
        } else {
            config.setParameters(Map.of(".accessKeyId", "sample", ".secretAccessKey", "test-only"));
        }
    }

    public static void main(String[] args) {
        DubboBootstrap bootstrap = JavaServer.bootstrap("auth-" + args[0], new String[] {"direct"});
        int port = Integer.parseInt(args[2]);
        if ("server".equals(args[0])) {
            ProtocolConfig protocol = new ProtocolConfig("tri", port);
            protocol.setHost("127.0.0.1");
            ServiceConfig<UserService> service = new ServiceConfig<>();
            service.setInterface(UserService.class);
            service.setRef(new JavaServer.UserServiceImpl() {
                @Override
                public String pick(int value) {
                    if (value == 8) {
                        return RpcContext.getServerAttachment().getAttachment("traceparent")
                                + " " + RpcContext.getServerAttachment().getAttachment("baggage");
                    }
                    return super.pick(value);
                }
            });
            service.setProtocol(protocol);
            service.setGroup("blue");
            service.setVersion("1.2");
            configure(service, args[1]);
            bootstrap.protocol(protocol).service(service).start();
            System.out.println("Serving UserService with " + args[1]);
            bootstrap.await();
        } else {
            ReferenceConfig<UserService> reference = new ReferenceConfig<>();
            reference.setInterface(UserService.class);
            reference.setGroup("blue");
            reference.setVersion("1.2");
            reference.setRetries(0);
            reference.setUrl("tri://localhost.:" + port);
            configure(reference, args[1]);
            bootstrap.reference(reference).start();
            try {
                RpcContext.getClientAttachment().setAttachment(
                        "traceparent", "00-0123456789abcdef0123456789abcdef-fedcba9876543210-01");
                System.out.println(reference.get().pick(7));
            } finally {
                bootstrap.stop();
            }
        }
    }
}
