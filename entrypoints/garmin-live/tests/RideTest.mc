import Toybox.Lang;
import Toybox.Test;

// A ride whose median is fixed, so a test can feed speeds without moving it.
class FixedRide extends Ride {
    function initialize(window, samples, hold) {
        Ride.initialize(window, samples, hold);
    }

    function median() {
        return 2.5;
    }
}

function feed(ride as Ride, speed, seconds) as Void {
    for (var i = 0; i < seconds; i += 1) {
        ride.add(speed);
    }
}

(:test)
function noFormBeforeTheMedianIsSet(logger) {
    var ride = new Ride(15, 60, 20);
    feed(ride, 2.5, 30);
    feed(ride, 3.5, 29);
    Test.assert(ride.level == 0); // 59 moving seconds: the run has no median to compare with yet
    feed(ride, 3.5, 1);
    Test.assert(ride.level == 1);
    return true;
}

(:test)
function theMedianIsTheMiddleMovingSpeed(logger) {
    var ride = new Ride(15, 60, 20);
    Test.assert(ride.median() == null);
    feed(ride, 2.0, 10);
    feed(ride, 2.5, 11);
    feed(ride, 4.0, 10);
    Test.assert((ride.median() - 2.51).abs() < 0.001); // the 0.02 m/s bucket holding 2.5
    return true;
}

(:test)
function aFormNeedsTheAverageNotOneFastSecond(logger) {
    var ride = new FixedRide(15, 15, 20);
    feed(ride, 2.5, 30);
    feed(ride, 4.0, 1); // one fast second barely moves a 15-second average
    Test.assert(ride.level == 0);
    feed(ride, 2.5, 30);
    Test.assert(ride.level == 0);
    return true;
}

(:test)
function formsStepOneLevelAtATimeAndHold(logger) {
    var ride = new FixedRide(1, 5, 6);
    feed(ride, 2.5, 10);
    feed(ride, 4.0, 1); // 1.5 times the median, above every threshold, yet only one level up
    Test.assert(ride.level == 1 && ride.from == 0 && ride.since == 0);
    Test.assert(ride.phase() == 0);
    feed(ride, 4.0, 1);
    Test.assert(ride.phase() == 1);
    feed(ride, 4.0, 1);
    Test.assert(ride.phase() == null);
    feed(ride, 4.0, 3);
    Test.assert(ride.level == 1); // held six seconds before the next step
    feed(ride, 4.0, 1);
    Test.assert(ride.level == 2 && ride.from == 1);
    feed(ride, 4.0, 6);
    Test.assert(ride.level == 3);
    feed(ride, 4.0, 30);
    Test.assert(ride.level == 3); // there is nothing above the cape
    feed(ride, 2.5, 6);
    Test.assert(ride.level == 2 && ride.from == 3); // down one level at a time as well
    Test.assert(ride.phase() == null);
    feed(ride, 2.5, 6);
    Test.assert(ride.level == 1);
    feed(ride, 2.5, 6);
    Test.assert(ride.level == 0);
    return true;
}

(:test)
function leavingAFormTakesThreePointsLess(logger) {
    var ride = new FixedRide(5, 5, 6);
    feed(ride, 2.5, 10);
    feed(ride, 2.5 * 1.07, 6);
    Test.assert(ride.level == 1);
    feed(ride, 2.5 * 1.04, 20);
    Test.assert(ride.level == 1); // below the 6% that started it, above the 3% that ends it
    feed(ride, 2.5 * 1.02, 6);
    Test.assert(ride.level == 0);
    return true;
}

(:test)
function walkingOrAPauseEndsAFormAtOnce(logger) {
    var ride = new FixedRide(5, 5, 6);
    feed(ride, 2.5, 10);
    feed(ride, 4.0, 2);
    Test.assert(ride.level == 1);
    ride.settle();
    Test.assert(ride.level == 0 && ride.from == 0 && ride.phase() == null); // no transition drawn
    feed(ride, 4.0, 2);
    Test.assert(ride.level == 0); // the trail again, and the hold starts over
    ride.reset();
    Test.assert(ride.level == 0 && ride.phase() == null);
    return true;
}

(:test)
function missingSpeedsAreSkipped(logger) {
    var ride = new FixedRide(5, 5, 6);
    feed(ride, null, 20);
    feed(ride, 0, 20);
    Test.assert(ride.level == 0 && ride.since == 0);
    feed(ride, 99.0, 10); // faster than the histogram reaches still counts, in its last bucket
    Test.assert(ride.level == 1);
    return true;
}

(:test)
function oneGpsSpikeDoesNotStartAForm(logger) {
    var ride = new FixedRide(15, 15, 6);
    feed(ride, 2.5, 30);
    feed(ride, 2.5 * 1.9, 1); // counted as 1.5 times the median, so the average stays under 6%
    Test.assert(ride.level == 0);
    return true;
}

(:test)
function aBreakRightAfterAChangeDrawsNoTransition(logger) {
    var ride = new FixedRide(1, 5, 6);
    feed(ride, 2.5, 10);
    feed(ride, 2.5 * 1.07, 7); // the scooter, held
    feed(ride, 2.5, 1);
    Test.assert(ride.level == 0 && ride.phase() == 0); // the street is still leaving
    ride.settle();
    Test.assert(ride.phase() == null);
    return true;
}

(:test)
function stayingInAFormNeedsOnlyTheLowerThreshold(logger) {
    var ride = new FixedRide(1, 5, 6);
    feed(ride, 2.5, 10);
    feed(ride, 2.5 * 1.25, 20);
    Test.assert(ride.level == 3);
    feed(ride, 2.5 * 1.18, 20); // under the 20% that started the cape, over the 17% that ends it
    Test.assert(ride.level == 3);
    feed(ride, 2.5 * 1.10, 6); // under 17%: one level down, to the car, which 10% still holds
    Test.assert(ride.level == 2);
    feed(ride, 2.5 * 1.10, 20);
    Test.assert(ride.level == 2);
    return true;
}

(:test)
function aTourChangesPlaceWithTheSameTransition(logger) {
    var ride = new Ride(15, 60, 20);
    ride.touring = true;
    feed(ride, 4.0, 100); // counted for the median, but no speed changes the place
    Test.assert(ride.level == 0 && ride.phase() == null);
    ride.visit(0);
    ride.visit(0);
    ride.visit(1);
    Test.assert(ride.level == 1 && ride.from == 0 && ride.phase() == 0);
    ride.visit(1);
    Test.assert(ride.phase() == 1);
    ride.visit(1);
    Test.assert(ride.phase() == null);
    ride.visit(3); // a field that starts mid-run goes straight to its place
    Test.assert(ride.level == 3 && ride.from == 1);
    ride.reset();
    Test.assert(ride.level == 0 && !ride.touring);
    return true;
}
