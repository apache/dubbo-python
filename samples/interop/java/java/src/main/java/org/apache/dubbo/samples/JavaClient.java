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

import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;

import org.apache.dubbo.common.stream.StreamObserver;
import org.apache.dubbo.config.ReferenceConfig;
import org.apache.dubbo.rpc.RpcContext;
import org.apache.dubbo.rpc.service.GenericService;

/** The Java consumer finds the Python services in the registry and calls them. */
public class JavaClient {

    public static void main(String[] args) throws Exception {
        ReferenceConfig<Greeter> greeterReference = new ReferenceConfig<>();
        greeterReference.setInterface(Greeter.class);
        ReferenceConfig<UserService> usersReference = new ReferenceConfig<>();
        usersReference.setInterface(UserService.class);
        ReferenceConfig<GenericService> genericReference = new ReferenceConfig<>();
        genericReference.setInterface(UserService.class.getName());
        genericReference.setGeneric("true");
        if (args.length > 0) {
            for (ReferenceConfig<?> reference : List.of(greeterReference, usersReference, genericReference)) {
                reference.setProtocol("tri");
                reference.setGroup("greetings");
                reference.setVersion("1.0.0");
                if (args[0].equals("direct")) {
                    reference.setUrl("tri://127.0.0.1:50051");
                }
            }
        }

        JavaServer.bootstrap("java-client", args)
                .reference(greeterReference)
                .reference(usersReference)
                .reference(genericReference)
                .start();
        Greeter greeter = greeterReference.get();
        UserService users = usersReference.get();

        // An attachment set here goes with the next call only.
        RpcContext.getClientAttachment().setAttachment("trace-id", "java-7f3a");
        System.out.println(greeter.sayHello(HelloRequest.newBuilder().setName("Alice").build()).getMessage());
        Replies stream = new Replies();
        greeter.sayHelloStream(HelloRequest.newBuilder().setName("Bob").build(), stream);
        stream.await();
        Replies all = new Replies();
        sendNames(greeter.greetAll(all));
        all.await();
        Replies chat = new Replies();
        sendNames(greeter.chat(chat));
        chat.await();

        RpcContext.getClientAttachment().setAttachment("trace-id", "java-7f3a");
        User alice = users.getUser(1);
        System.out.println(alice);
        try {
            users.getUser(42);
        } catch (IllegalArgumentException error) {
            System.out.println(error);
        }
        System.out.println(users.pick(7));
        System.out.println(users.pick(7L));
        System.out.println(users.pick((Integer) null));
        System.out.println(users.pick("go", 2));
        System.out.println(users.pick(alice));
        System.out.println(users.pick(Map.of("name", "Alice")));
        System.out.println(users.pick(List.of("Alice", "Bob")));
        System.out.println(users.pick(new String[] {"Alice", "Bob"}));
        System.out.println(users.pick(UserService.Role.READER));
        GenericService generic = genericReference.get();
        System.out.println(generic.$invoke("pick", new String[] {"long"}, new Object[] {8L}));
        System.out.println(generic.$invoke("pick", null, new Object[] {"go", 3}));
        // Exiting stops Dubbo through its shutdown hook.
        System.exit(0);
    }

    private static void sendNames(StreamObserver<HelloRequest> requests) {
        for (String name : List.of("Alice", "Bob")) {
            requests.onNext(HelloRequest.newBuilder().setName(name).build());
        }
        requests.onCompleted();
    }

    private static class Replies implements StreamObserver<HelloReply> {
        private final CompletableFuture<Void> done = new CompletableFuture<>();

        void await() throws Exception {
            done.get(10, TimeUnit.SECONDS);
        }

        @Override
        public void onNext(HelloReply reply) {
            System.out.println(reply.getMessage());
        }

        @Override
        public void onError(Throwable error) {
            done.completeExceptionally(error);
        }

        @Override
        public void onCompleted() {
            done.complete(null);
        }
    }
}
