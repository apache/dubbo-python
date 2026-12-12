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

import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import org.apache.dubbo.common.stream.StreamObserver;
import org.apache.dubbo.config.ApplicationConfig;
import org.apache.dubbo.config.ProtocolConfig;
import org.apache.dubbo.config.RegistryConfig;
import org.apache.dubbo.config.ServiceConfig;
import org.apache.dubbo.config.SslConfig;
import org.apache.dubbo.config.bootstrap.DubboBootstrap;
import org.apache.dubbo.rpc.RpcContext;

/** The Java provider. With a registry and metadata mode, both services use Triple. */
public class JavaServer {

    static class GreeterImpl extends DubboGreeterTriple.GreeterImplBase {
        @Override
        public HelloReply sayHello(HelloRequest request) {
            System.out.println("[" + traceId() + "] sayHello(" + request.getName() + ")");
            return reply("Hello, " + request.getName() + ", from Java!");
        }

        @Override
        public void sayHelloStream(HelloRequest request, StreamObserver<HelloReply> replies) {
            for (int count = 1; count <= 3; count++) {
                replies.onNext(reply("Hello #" + count + ", " + request.getName() + ", from Java!"));
            }
            replies.onCompleted();
        }

        @Override
        public StreamObserver<HelloRequest> greetAll(StreamObserver<HelloReply> replies) {
            return greetings(replies, true);
        }

        @Override
        public StreamObserver<HelloRequest> chat(StreamObserver<HelloReply> replies) {
            return greetings(replies, false);
        }

        private StreamObserver<HelloRequest> greetings(StreamObserver<HelloReply> replies, boolean collect) {
            return new StreamObserver<>() {
                private final List<String> names = new ArrayList<>();

                @Override
                public void onNext(HelloRequest request) {
                    if (collect) {
                        names.add(request.getName());
                    } else {
                        replies.onNext(reply("Chat with " + request.getName() + " from Java"));
                    }
                }

                @Override
                public void onError(Throwable error) {
                    replies.onError(error);
                }

                @Override
                public void onCompleted() {
                    if (collect) {
                        replies.onNext(reply("Hello " + String.join(" and ", names) + " from Java"));
                    }
                    replies.onCompleted();
                }
            };
        }

        private static HelloReply reply(String message) {
            return HelloReply.newBuilder().setMessage(message).build();
        }
    }

    static class UserServiceImpl implements UserService {
        @Override
        public User getUser(long id) {
            System.out.println("[" + traceId() + "] getUser(" + id + ")");
            if (id != 1) {
                throw new IllegalArgumentException("no user has ID " + id);
            }
            return new User(1, "Alice", "alice@example.com");
        }

        @Override
        public String pick(int value) {
            return "int " + value;
        }

        @Override
        public String pick(long value) {
            return "long " + value;
        }

        @Override
        public String pick(Integer value) {
            return "boxed " + value;
        }

        @Override
        public String pick(String name, int count) {
            return name.repeat(count);
        }

        @Override
        public String pick(User user) {
            return "user " + user.getName();
        }

        @Override
        public String pick(Map<String, String> fields) {
            return "map " + fields.get("name");
        }

        @Override
        public String pick(List<String> names) {
            return "list " + String.join(",", names);
        }

        @Override
        public String pick(String[] names) {
            return "array " + String.join(",", names);
        }

        @Override
        public Role pick(Role role) {
            return role == Role.READER ? Role.WRITER : Role.READER;
        }
    }

    /** The trace id among the attachments that the caller sent with the call being served. */
    static String traceId() {
        return RpcContext.getServerAttachment().getAttachment("trace-id");
    }

    static DubboBootstrap bootstrap(String name, String[] args) {
        ApplicationConfig app = new ApplicationConfig(name);
        app.setQosEnable(false);
        if (args.length > 0 && args[0].equals("direct")) {
            DubboBootstrap direct = DubboBootstrap.getInstance().application(app).registry(new RegistryConfig("N/A"));
            if (args.length > 1) {
                Path directory = Path.of(args[2]);
                String cert = directory.resolve("localhost-cert.pem").toString();
                String key = directory.resolve("localhost-key.pem").toString();
                SslConfig tls = new SslConfig();
                tls.setServerKeyCertChainPath(cert);
                tls.setServerPrivateKeyPath(key);
                if (args[1].equals("mtls")) {
                    tls.setServerTrustCertCollectionPath(cert);
                }
                direct.ssl(tls);
            }
            return direct;
        }
        RegistryConfig registry = new RegistryConfig(args.length == 0 ? "nacos://127.0.0.1:8848" : args[0]);
        if (args.length > 0) {
            System.setProperty("dubbo.application.migration.step", "FORCE_APPLICATION");
            System.setProperty("dubbo.application.service-discovery.migration", "FORCE_APPLICATION");
            app.setRegisterMode("instance");
            app.setMetadataType(args[1]);
            if (args.length > 4) {
                app.setMetadataServiceProtocol(args[4]);
            }
            registry.setRegisterMode("instance");
            registry.setUseAsConfigCenter(false);
            if (args.length > 2) {
                registry.setGroup(args[2]);
            }
        }
        return DubboBootstrap.getInstance().application(app).registry(registry);
    }

    public static void main(String[] args) {
        boolean tripleOnly = args.length > 0;
        ProtocolConfig triple = new ProtocolConfig("tri", args.length > 3 ? Integer.parseInt(args[3]) : 50052);
        if (args.length > 1 && args[0].equals("direct")) {
            triple.setSslEnabled(true);
        }
        ProtocolConfig dubbo = new ProtocolConfig("dubbo", 20881);

        ServiceConfig<DubboGreeterTriple.GreeterImplBase> greeter = new ServiceConfig<>();
        greeter.setInterface(Greeter.class);
        greeter.setRef(new GreeterImpl());
        greeter.setProtocol(triple);

        ServiceConfig<UserService> users = new ServiceConfig<>();
        users.setInterface(UserService.class);
        users.setRef(new UserServiceImpl());
        users.setProtocol(tripleOnly ? triple : dubbo);
        if (tripleOnly) {
            for (ServiceConfig<?> service : List.of(greeter, users)) {
                service.setGroup("greetings");
                service.setVersion("1.0.0");
            }
        }

        bootstrap("java-server", args)
                .protocols(tripleOnly ? List.of(triple) : List.of(triple, dubbo))
                .service(greeter)
                .service(users)
                .start();
        System.out.println("Serving Greeter on tri:" + triple.getPort() + " and UserService on "
                + (tripleOnly ? "tri:" + triple.getPort() : "dubbo:20881"));
        DubboBootstrap.getInstance().await();
    }
}
