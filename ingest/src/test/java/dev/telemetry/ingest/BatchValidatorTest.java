package dev.telemetry.ingest;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.IOException;
import java.math.BigInteger;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.http.HttpStatus;
import org.springframework.web.server.ResponseStatusException;

class BatchValidatorTest {

  static final long SECOND = 1794233040L;
  static final long NOW = SECOND * 1000 + 500;
  static final String SENSOR = "engine-1.tank_pressure";

  static BatchValidator validatorAt(long nowMillis) {
    try {
      return new BatchValidator(
          "../sensors.yaml",
          "../contracts",
          Clock.fixed(Instant.ofEpochMilli(nowMillis), ZoneOffset.UTC));
    } catch (IOException e) {
      throw new IllegalStateException(e);
    }
  }

  @Test
  void configThatBreaksTheSensorsSchemaFailsStartup(@TempDir Path dir) throws IOException {
    var config = dir.resolve("sensors.yaml");
    Files.writeString(
        config, Files.readString(Path.of("../sensors.yaml")).replace("rateHz:", "rateHertz:"));
    var e =
        assertThrows(
            IllegalStateException.class,
            () -> new BatchValidator(config.toString(), "../contracts", Clock.systemUTC()));
    assertTrue(e.getMessage().contains("rateHz"), e.getMessage());
  }

  static Map<String, Object> reading(Object sensorId, Object ts, Object value, Object unit) {
    Map<String, Object> r = new HashMap<>();
    r.put("sensorId", sensorId);
    r.put("ts", ts);
    r.put("value", value);
    r.put("unit", unit);
    return r;
  }

  static Map<String, Object> good(long ts) {
    return reading(SENSOR, ts, 340.4, "kPa");
  }

  static Batch batch(List<Map<String, Object>> readings) {
    return new Batch(1, "20261109T140300Z-7f3a", "ascent", "engine-1", SECOND, readings);
  }

  /** A batch of one good and one corrupt reading: the corrupt one is dropped and counted. */
  void assertDropped(
      BatchValidator validator, Map<String, Object> corrupt, Map<String, Integer> counts) {
    var result = validator.validate(batch(List.of(good(SECOND * 1000), corrupt)));
    assertEquals(1, result.accepted());
    assertEquals(1, result.rejected());
    assertEquals(
        Map.of(SENSOR, List.of(Map.of("ts", SECOND * 1000, "value", 340.4))),
        result.message().get("readings"));
    assertEquals(counts, result.message().get("rejectedCounts"));
  }

  @Test
  void validReadingsAreGroupedBySensor() {
    var readings = new ArrayList<>(List.of(good(SECOND * 1000), good(SECOND * 1000 + 100)));
    readings.add(reading("engine-1.chamber_temp", SECOND * 1000, 3300.5, "K"));
    var result = validatorAt(NOW).validate(batch(readings));
    assertEquals(3, result.accepted());
    assertEquals(0, result.rejected());
    var grouped = (Map<?, ?>) result.message().get("readings");
    assertEquals(2, ((List<?>) grouped.get(SENSOR)).size());
    assertEquals(1, ((List<?>) grouped.get("engine-1.chamber_temp")).size());
    assertEquals(Map.of(), result.message().get("rejectedCounts"));
    assertEquals(NOW, result.message().get("receivedAt"));
  }

  @Test
  void wrongUnit() {
    assertDropped(validatorAt(NOW), reading(SENSOR, SECOND * 1000, 1.0, "psi"), Map.of(SENSOR, 1));
  }

  @Test
  void missingField() {
    var r = good(SECOND * 1000);
    r.remove("value");
    assertDropped(validatorAt(NOW), r, Map.of(SENSOR, 1));
  }

  @Test
  void wrongTypedField() {
    assertDropped(
        validatorAt(NOW), reading(SENSOR, SECOND * 1000, "340", "kPa"), Map.of(SENSOR, 1));
  }

  @Test
  void stale() {
    // skew.staleSeconds is 5: a reading 5.4 s old passes, 6.4 s old does not.
    var ts = SECOND * 1000 + 100;
    assertEquals(1, validatorAt(ts + 5000).validate(batch(List.of(good(ts)))).accepted());
    var result = validatorAt(ts + 6000).validate(batch(List.of(good(ts))));
    assertEquals(1, result.rejected());
    assertEquals(Map.of(SENSOR, 1), result.message().get("rejectedCounts"));
  }

  @Test
  void future() {
    // skew.futureSeconds is 2: a reading 1.95 s ahead passes, one 2.05 s ahead does not.
    var now = SECOND * 1000 - 1950;
    assertDropped(validatorAt(now), good(SECOND * 1000 + 100), Map.of(SENSOR, 1));
  }

  static Batch batchAt(long second) {
    return new Batch(1, "20261109T140300Z-7f3a", "ascent", "engine-1", second, List.of());
  }

  static void assertRefused(BatchValidator validator, Batch batch) {
    var e = assertThrows(ResponseStatusException.class, () -> validator.validate(batch));
    assertEquals(HttpStatus.BAD_REQUEST, e.getStatusCode());
  }

  @Test
  void batchBeyondTheFutureSkewIsRefused() {
    assertEquals(
        SECOND,
        validatorAt(SECOND * 1000 - 2000).validate(batchAt(SECOND)).message().get("second"));
    assertRefused(validatorAt(SECOND * 1000 - 2001), batchAt(SECOND));
  }

  @Test
  void secondBelowTenDigitsIsRefused() {
    var v = validatorAt(NOW);
    assertEquals(1_000_000_000L, v.validate(batchAt(1_000_000_000L)).message().get("second"));
    for (long second : new long[] {999_999_999L, 0, -1, Long.MIN_VALUE}) {
      assertRefused(v, batchAt(second));
    }
  }

  @Test
  void nonFiniteValue() {
    assertDropped(
        validatorAt(NOW),
        reading(SENSOR, SECOND * 1000, Double.POSITIVE_INFINITY, "kPa"),
        Map.of(SENSOR, 1));
  }

  @Test
  void valueDynamoDbCannotStoreIsCorrupt() {
    for (Number value :
        new Number[] {
          1e126,
          -1e126,
          1e-131,
          -1e-131,
          Double.MIN_VALUE,
          Double.NaN,
          BigInteger.TEN.pow(38), // 39 digits
          BigInteger.TEN.pow(38).negate(),
          BigInteger.TEN.pow(400)
        }) {
      assertDropped(
          validatorAt(NOW), reading(SENSOR, SECOND * 1000, value, "kPa"), Map.of(SENSOR, 1));
    }
  }

  @Test
  void valueAtTheEdgeOfWhatDynamoDbStoresIsKept() {
    var most = BigInteger.TEN.pow(38).subtract(BigInteger.ONE);
    for (Number value :
        new Number[] {
          0, 0.0, -0.0, 1e-130, -1e-130, 9.99e125, -9.99e125, Long.MIN_VALUE, most, most.negate()
        }) {
      var result =
          validatorAt(NOW).validate(batch(List.of(reading(SENSOR, SECOND * 1000, value, "kPa"))));
      assertEquals(
          Map.of(SENSOR, List.of(Map.of("ts", SECOND * 1000, "value", value))),
          result.message().get("readings"));
    }
  }

  @Test
  void otherEnginesSensorCountsOnlyInTotal() {
    assertDropped(
        validatorAt(NOW), reading("engine-2.tank_pressure", SECOND * 1000, 1.0, "kPa"), Map.of());
  }

  @Test
  void unknownSensorType() {
    assertDropped(
        validatorAt(NOW),
        reading("engine-1.warp_core", SECOND * 1000, 1.0, "kPa"),
        Map.of("engine-1.warp_core", 1));
  }

  @Test
  void tsOutsideBatchSecond() {
    assertDropped(validatorAt(NOW), good(SECOND * 1000 + 1000), Map.of(SENSOR, 1));
    assertDropped(validatorAt(NOW), good(SECOND * 1000 - 1), Map.of(SENSOR, 1));
  }

  @Test
  void unattributableCorruptReadingOnlyCountsInTotal() {
    var result =
        validatorAt(NOW).validate(batch(List.of(reading("garbage", SECOND * 1000, 1.0, "kPa"))));
    assertEquals(1, result.rejected());
    assertEquals(Map.of(), result.message().get("rejectedCounts"));
    assertEquals(Map.of(), result.message().get("readings"));
  }

  @Test
  void sensorWithAllReadingsRejectedAppearsOnlyInRejectedCounts() {
    var result =
        validatorAt(NOW).validate(batch(List.of(reading(SENSOR, SECOND * 1000, 1.0, "psi"))));
    assertEquals(Map.of(), result.message().get("readings"));
    assertEquals(Map.of(SENSOR, 1), result.message().get("rejectedCounts"));
  }

  static Batch batchOf(String flightId) {
    return new Batch(1, flightId, "ascent", "engine-1", SECOND, List.of());
  }

  @Test
  void flightIdThatIsNoRealUtcTimeIsRefused() {
    var v = validatorAt(NOW);
    for (var time :
        new String[] {
          "20261301T000000Z", // month 13
          "20260931T000000Z", // 31 September
          "20260229T000000Z", // no leap year
          "20261100T000000Z",
          "20261109T240000Z",
          "20261109T146000Z",
          "20261109T140360Z",
          "00000101T000000Z" // no year 0 in the processor's calendar
        }) {
      assertRefused(v, batchOf(time + "-7f3a"));
    }
    for (var id : new String[] {"20280229T235959Z-7f3a", "20261109T000000Z-0123456789abcdef"}) {
      assertEquals(id, v.validate(batchOf(id)).message().get("flightId"));
    }
  }

  @Test
  void flightIdThatBreaksThePatternIsRefused() {
    var v = validatorAt(NOW);
    for (var id :
        new String[] {"", "20261109T140300Z", "20261109T140300Z-7F3A", "20261109T140300Z-7f3a\n"}) {
      assertRefused(v, batchOf(id));
    }
  }

  @Test
  void badEnvelopeThrows() {
    var v = validatorAt(NOW);
    var id = "20261109T140300Z-7f3a";
    assertThrows(
        ResponseStatusException.class,
        () -> v.validate(new Batch(2, id, "ascent", "engine-1", SECOND, List.of())));
    assertThrows(
        ResponseStatusException.class,
        () -> v.validate(new Batch(1, id, "warp", "engine-1", SECOND, List.of())));
    assertThrows(
        ResponseStatusException.class,
        () -> v.validate(new Batch(1, id, "ascent", "engine-1", Long.MAX_VALUE, List.of())));
    assertThrows(
        ResponseStatusException.class,
        () -> v.validate(new Batch(1, id, "ascent", "engine-1", SECOND, null)));
  }
}
