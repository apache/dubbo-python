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

import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;

import org.apache.dubbo.common.URL;
import org.apache.dubbo.common.extension.Activate;
import org.apache.dubbo.common.ssl.Cert;
import org.apache.dubbo.common.ssl.CertProvider;
import org.apache.dubbo.common.ssl.ProviderCert;
import org.apache.dubbo.config.ApplicationConfig;
import org.apache.dubbo.config.ReferenceConfig;
import org.apache.dubbo.config.RegistryConfig;
import org.apache.dubbo.config.bootstrap.DubboBootstrap;
import org.apache.dubbo.samples.Greeter;
import org.apache.dubbo.samples.HelloRequest;
import org.apache.dubbo.samples.UserService;

/** Local probe for Dubbo builds with client ALPN support. Compile separately from the release sample. */
@Activate
public class LocalTlsClient implements CertProvider {
    private static final int PORT = 50054;

    @Override
    public boolean isSupport(URL address) {
        return address.getPort() == PORT && "localhost.".equalsIgnoreCase(address.getHost());
    }

    @Override
    public ProviderCert getProviderConnectionConfig(URL address) {
        return null;
    }

    @Override
    public Cert getConsumerConnectionConfig(URL address) {
        Path directory = Path.of(System.getProperty("certDir"));
        boolean mutual = Boolean.getBoolean("clientIdentity");
        try {
            byte[] trust = Files.readAllBytes(directory.resolve("localhost-cert.pem"));
            byte[] key = mutual ? Files.readAllBytes(directory.resolve("localhost-key.pem")) : null;
            return new Cert(mutual ? trust : null, key, trust) {
                @Override
                public String[] getApplicationProtocols() {
                    return new String[] {"h2"};
                }
            };
        } catch (IOException error) {
            throw new UncheckedIOException(error);
        }
    }

    private static <T> ReferenceConfig<T> reference(Class<T> type) {
        ReferenceConfig<T> reference = new ReferenceConfig<>();
        reference.setInterface(type);
        reference.setGroup("greetings");
        reference.setVersion("1.0.0");
        reference.setProtocol("tri");
        // A fully qualified loopback name keeps Dubbo from replacing the host with the machine IP.
        reference.setUrl("tri://localhost.:" + PORT);
        reference.setRetries(0);
        return reference;
    }

    public static void main(String[] args) {
        ApplicationConfig app = new ApplicationConfig("local-tls-client");
        app.setQosEnable(false);
        ReferenceConfig<Greeter> greeter = reference(Greeter.class);
        ReferenceConfig<UserService> users = reference(UserService.class);
        DubboBootstrap bootstrap = DubboBootstrap.getInstance()
                .application(app)
                .registry(new RegistryConfig("N/A"))
                .reference(greeter)
                .reference(users);
        try {
            bootstrap.start();
            HelloRequest request = HelloRequest.newBuilder().setName("TLS").build();
            String greeting = greeter.get().sayHello(request).getMessage();
            String picked = users.get().pick(2147483648L);
            if (!"Hello, TLS, from Python!".equals(greeting) || !"long 2147483648".equals(picked)) {
                throw new AssertionError(greeting + " / " + picked);
            }
            System.out.println(greeting);
            System.out.println(picked);
        } finally {
            bootstrap.stop();
        }
    }
}
