package ReplayCDM;
use strict;
use warnings;
use GLPI::Agent::SNMP::HpCDM;
use LWP::Protocol::https;
use HTTP::Response;

# Test-only transport. Keep the real URL construction, JSON decoder and XML writer.
my %responses = (
    '/cdm/deviceUsage/v1/lifetimeCounters' => '{
        "printUsage": {
            "impressions":{"total":10140,"monochrome":7104,"color":3036},
            "copyImpressions":{"total":86},
            "sheets":{"total":9595,"simplex":9050,"duplex":545}
        },
        "scanUsage":{"totalImages":151,"copyImages":76,"sendImages":75,"faxImages":0}
    }',
    '/cdm/supply/v1/suppliesPublic' => '{"suppliesList":[
        {"supplyType":"tonerCartridge","supplyColorCode":"K","percentLifeDisplay":90},
        {"supplyType":"tonerCartridge","supplyColorCode":"C","percentLifeDisplay":80},
        {"supplyType":"tonerCartridge","supplyColorCode":"M","percentLifeDisplay":90},
        {"supplyType":"tonerCartridge","supplyColorCode":"Y","percentLifeDisplay":80},
        {"supplyType":"imageTransferKit","supplyState":"ok"}
    ]}'
);

no warnings 'redefine';
*GLPI::Agent::SNMP::HpCDM::_peer = sub { '192.0.2.1' };
*LWP::UserAgent::get = sub {
    my ($ua, $url) = @_;
    my $path = $url;
    $path =~ s{^https://192\.0\.2\.1/}{/} or die "Unexpected URL: $url";
    my $body = $responses{$path} or die "Unknown CDM endpoint: $path";
    return HTTP::Response->new(200, 'OK', ['Content-Type' => 'application/json'], $body);
};
1;
