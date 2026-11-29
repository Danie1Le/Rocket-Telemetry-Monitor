package dev.telemetry.ingest;

import static org.assertj.core.api.Assertions.assertThat;

import org.junit.jupiter.api.Test;
import software.amazon.awssdk.auth.credentials.DefaultCredentialsProvider;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;

class AwsConfigTest {

  private final AwsConfig config = new AwsConfig();

  // Real AWS: leaving the provider alone keeps the default chain, which is what picks up IRSA.
  @Test
  void noEndpointUsesDefaultCredentialsChain() {
    try (var sqs = config.sqsClient("us-east-1", "");
        var dynamo = config.dynamoDbClient("us-east-1", "")) {
      assertThat(sqs.serviceClientConfiguration().credentialsProvider())
          .isInstanceOf(DefaultCredentialsProvider.class);
      assertThat(dynamo.serviceClientConfiguration().credentialsProvider())
          .isInstanceOf(DefaultCredentialsProvider.class);
    }
  }

  @Test
  void endpointOverrideUsesStaticLocalCredentials() {
    try (var sqs = config.sqsClient("us-east-1", "http://localhost:9324")) {
      assertThat(sqs.serviceClientConfiguration().credentialsProvider())
          .isInstanceOf(StaticCredentialsProvider.class);
    }
  }
}
